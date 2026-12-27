#define _GNU_SOURCE
#include <stdint.h>
#include <sys/mman.h>
#include <unistd.h>
#include <errno.h>
#include <signal.h>
#include <time.h>
#include <linux/futex.h>
#include <sys/syscall.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <fcntl.h>
#include <sys/random.h>
typedef struct {
    uint32_t active;
    uint32_t owner;
    uint64_t txid;
    uint64_t token;
} SqlppSnapSlot;
typedef struct {
    uint64_t magic;
    uint32_t locked;
    uint32_t owner;
    uint64_t base_txid;
    uint64_t base_pages;
    uint64_t epoch;
    uint64_t gc_limit;
    uint64_t snap_epochs[256];
    /* Explicit cross-process WAL group commit state. */
    uint64_t sync_epoch;
    uint64_t sync_pending_end;
    uint64_t sync_synced_end;
    uint32_t sync_leader;
    uint32_t sync_seq;
    uint32_t sync_failed;
    uint32_t sync_pad;
    /* --- v2 additions (append-only; offsets above unchanged) --- */
    uint64_t pub_last_txid;
    uint64_t pub_wal_end;
    uint32_t fifo_next_ticket;
    uint32_t fifo_now_serving;
    uint64_t snap_epochs_hi[768];
    SqlppSnapSlot snap_slots[1024];
    /* --- v3 additions (append-only; offsets above unchanged) ---
       Explicit shared freelist stacks (caller holds the main shm lock):
       `free_ids` is the chain-ordered free-page stack (top = array end);
       `free_ret_ids` holds pages returned by failed/conflicted transactions
       until a later commit re-links them into the durable page-0 chain. */
    uint64_t free_gen;
    uint64_t free_count;
    uint64_t free_ret_count;
    uint64_t free_ids[65536];
    uint64_t free_ret_ids[4096];
} SqlppShmLock;
#define SQLPP_SHM_MAGIC 0x33504c505053484dULL
#define SQLPP_SHM_LEN 593920ULL
#define SQLPP_SNAP_SLOTS 1024
#define SQLPP_FREE_CAP 65536ULL
#define SQLPP_FREE_RET_CAP 4096ULL
uint64_t sqlpp_shm_map(int32_t fd, uint64_t len) { if (fd < 0) return 0; if (len < SQLPP_SHM_LEN) len = SQLPP_SHM_LEN; void *p = mmap(NULL, (size_t)len, PROT_READ|PROT_WRITE, MAP_SHARED, fd, 0); if (p == MAP_FAILED) return 0; return (uint64_t)(uintptr_t)p; }
int32_t sqlpp_shm_unmap(uint64_t ptr, uint64_t len) { if (ptr == 0) return 0; if (len < SQLPP_SHM_LEN) len = SQLPP_SHM_LEN; munmap((void *)(uintptr_t)ptr, (size_t)len); return 0; }
int32_t sqlpp_shm_init(uint64_t ptr) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    if (__atomic_load_n(&s->magic, __ATOMIC_ACQUIRE) == SQLPP_SHM_MAGIC) return 0;
    for (size_t i = 0; i < sizeof(SqlppShmLock) / sizeof(uint64_t); ++i) {
        __atomic_store_n(&((uint64_t *)s)[i], 0ULL, __ATOMIC_RELAXED);
    }
    __atomic_store_n(&s->epoch, 1ULL, __ATOMIC_RELAXED);
    __atomic_store_n(&s->magic, SQLPP_SHM_MAGIC, __ATOMIC_RELEASE);
    return 1;
}
uint64_t sqlpp_shm_base_txid(uint64_t ptr) { if (ptr == 0) return 0; return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->base_txid, __ATOMIC_ACQUIRE); }
uint64_t sqlpp_shm_base_pages(uint64_t ptr) { if (ptr == 0) return 0; return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->base_pages, __ATOMIC_ACQUIRE); }
uint64_t sqlpp_shm_epoch(uint64_t ptr) { if (ptr == 0) return 0; return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->epoch, __ATOMIC_ACQUIRE); }
uint64_t sqlpp_shm_gc_limit(uint64_t ptr) { if (ptr == 0) return 0; return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->gc_limit, __ATOMIC_ACQUIRE); }
int32_t sqlpp_shm_set_checkpoint(uint64_t ptr, uint64_t base_txid, uint64_t base_pages, uint64_t epoch, uint64_t gc_limit) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    __atomic_store_n(&s->base_txid, base_txid, __ATOMIC_RELAXED);
    __atomic_store_n(&s->base_pages, base_pages, __ATOMIC_RELAXED);
    __atomic_store_n(&s->gc_limit, gc_limit, __ATOMIC_RELAXED);
    __atomic_store_n(&s->epoch, epoch, __ATOMIC_RELEASE);
    return 0;
}
int32_t sqlpp_shm_set_gc_limit(uint64_t ptr, uint64_t gc_limit) {
    if (ptr == 0) return -1;
    __atomic_store_n(&((SqlppShmLock *)(uintptr_t)ptr)->gc_limit, gc_limit, __ATOMIC_RELEASE);
    return 0;
}
static int sqlpp_pid_dead(uint32_t pid);
static inline uint64_t *snap_epoch_ptr(SqlppShmLock *s, uint64_t slot) {
    return slot < 256 ? &s->snap_epochs[slot] : &s->snap_epochs_hi[slot - 256];
}
int32_t sqlpp_shm_snap_epoch_set(uint64_t ptr, uint64_t slot, uint64_t epoch) {
    if (ptr == 0 || slot >= SQLPP_SNAP_SLOTS) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    __atomic_store_n(snap_epoch_ptr(s, slot), epoch, __ATOMIC_RELEASE);
    return 0;
}
int32_t sqlpp_shm_snap_epoch_clear(uint64_t ptr, uint64_t slot) {
    if (ptr == 0 || slot >= SQLPP_SNAP_SLOTS) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    __atomic_store_n(snap_epoch_ptr(s, slot), 0ULL, __ATOMIC_RELEASE);
    return 0;
}
uint64_t sqlpp_shm_min_snap_epoch(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t best = 0;
    for (int i = 0; i < SQLPP_SNAP_SLOTS; ++i) {
        uint64_t e = __atomic_load_n(snap_epoch_ptr(s, (uint64_t)i), __ATOMIC_ACQUIRE);
        if (e != 0 && (best == 0 || e < best)) best = e;
    }
    return best;
}
int32_t sqlpp_shm_pub_set(uint64_t ptr, uint64_t last_txid, uint64_t wal_end) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    __atomic_store_n(&s->pub_wal_end, wal_end, __ATOMIC_RELAXED);
    __atomic_store_n(&s->pub_last_txid, last_txid, __ATOMIC_RELEASE);
    return 0;
}
uint64_t sqlpp_shm_pub_last_txid(uint64_t ptr) { if (ptr == 0) return 0; return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->pub_last_txid, __ATOMIC_ACQUIRE); }
uint64_t sqlpp_shm_pub_wal_end(uint64_t ptr) { if (ptr == 0) return 0; return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->pub_wal_end, __ATOMIC_ACQUIRE); }
uint64_t sqlpp_shm_free_push(uint64_t ptr, uint64_t id) {
    if (ptr == 0 || id == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t n = __atomic_load_n(&s->free_count, __ATOMIC_ACQUIRE);
    if (n >= SQLPP_FREE_CAP) return 0;
    __atomic_store_n(&s->free_ids[n], id, __ATOMIC_RELAXED);
    __atomic_store_n(&s->free_count, n + 1, __ATOMIC_RELEASE);
    return 1;
}
uint64_t sqlpp_shm_free_pop(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t n = __atomic_load_n(&s->free_count, __ATOMIC_ACQUIRE);
    if (n == 0) return 0;
    n -= 1;
    uint64_t id = __atomic_load_n(&s->free_ids[n], __ATOMIC_RELAXED);
    __atomic_store_n(&s->free_count, n, __ATOMIC_RELEASE);
    return id;
}
uint64_t sqlpp_shm_free_top(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t n = __atomic_load_n(&s->free_count, __ATOMIC_ACQUIRE);
    if (n == 0) return 0;
    return __atomic_load_n(&s->free_ids[n - 1], __ATOMIC_RELAXED);
}
uint64_t sqlpp_shm_free_count(uint64_t ptr) {
    if (ptr == 0) return 0;
    return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->free_count, __ATOMIC_ACQUIRE);
}
uint64_t sqlpp_shm_free_push_ret(uint64_t ptr, uint64_t id) {
    if (ptr == 0 || id == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t n = __atomic_load_n(&s->free_ret_count, __ATOMIC_ACQUIRE);
    if (n >= SQLPP_FREE_RET_CAP) return 0;
    __atomic_store_n(&s->free_ret_ids[n], id, __ATOMIC_RELAXED);
    __atomic_store_n(&s->free_ret_count, n + 1, __ATOMIC_RELEASE);
    return 1;
}
uint64_t sqlpp_shm_free_pop_ret(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t n = __atomic_load_n(&s->free_ret_count, __ATOMIC_ACQUIRE);
    if (n == 0) return 0;
    n -= 1;
    uint64_t id = __atomic_load_n(&s->free_ret_ids[n], __ATOMIC_RELAXED);
    __atomic_store_n(&s->free_ret_count, n, __ATOMIC_RELEASE);
    return id;
}
uint64_t sqlpp_shm_free_gen(uint64_t ptr) {
    if (ptr == 0) return 0;
    return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->free_gen, __ATOMIC_ACQUIRE);
}
int32_t sqlpp_shm_free_clear(uint64_t ptr) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    __atomic_store_n(&s->free_count, 0ULL, __ATOMIC_RELEASE);
    __atomic_store_n(&s->free_ret_count, 0ULL, __ATOMIC_RELEASE);
    __atomic_store_n(&s->free_gen, __atomic_load_n(&s->free_gen, __ATOMIC_ACQUIRE) + 1ULL, __ATOMIC_RELEASE);
    return 0;
}
static int snap_slot_claimable(SqlppShmLock *s, uint64_t slot) {
    SqlppSnapSlot *sl = &s->snap_slots[slot];
    uint32_t active = __atomic_load_n(&sl->active, __ATOMIC_ACQUIRE);
    if (active == 0) return 1;
    uint32_t owner = __atomic_load_n(&sl->owner, __ATOMIC_ACQUIRE);
    return sqlpp_pid_dead(owner);
}
static void snap_slot_clear(SqlppShmLock *s, uint64_t slot) {
    SqlppSnapSlot *sl = &s->snap_slots[slot];
    __atomic_store_n(snap_epoch_ptr(s, slot), 0ULL, __ATOMIC_RELAXED);
    __atomic_store_n(&sl->owner, 0u, __ATOMIC_RELAXED);
    __atomic_store_n(&sl->txid, 0ULL, __ATOMIC_RELAXED);
    __atomic_store_n(&sl->token, 0ULL, __ATOMIC_RELAXED);
    __atomic_store_n(&sl->active, 0u, __ATOMIC_RELEASE);
}
/* Claim a snapshot slot (hint tried first, then full scan reclaiming
   dead-owner slots). Caller holds the shared main lock. Returns the slot
   index or UINT64_MAX when every slot is owned by a live process. */
uint64_t sqlpp_shm_snap_claim(uint64_t ptr, uint64_t hint, uint64_t epoch, uint64_t txid, uint64_t token, uint64_t pid) {
    if (ptr == 0) return UINT64_MAX;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    for (int attempt = 0; attempt < 2; ++attempt) {
        uint64_t start = attempt == 0 ? hint : 0;
        uint64_t count = attempt == 0 ? 1 : SQLPP_SNAP_SLOTS;
        if (attempt == 0 && hint >= SQLPP_SNAP_SLOTS) continue;
        for (uint64_t i = start; i < start + count && i < SQLPP_SNAP_SLOTS; ++i) {
            if (!snap_slot_claimable(s, i)) continue;
            SqlppSnapSlot *sl = &s->snap_slots[i];
            __atomic_store_n(&sl->owner, (uint32_t)pid, __ATOMIC_RELEASE);
            __atomic_store_n(&sl->txid, txid, __ATOMIC_RELEASE);
            __atomic_store_n(&sl->token, token, __ATOMIC_RELAXED);
            __atomic_store_n(snap_epoch_ptr(s, i), epoch, __ATOMIC_RELAXED);
            __atomic_store_n(&sl->active, 1u, __ATOMIC_RELEASE);
            return i;
        }
    }
    return UINT64_MAX;
}
int32_t sqlpp_shm_snap_release(uint64_t ptr, uint64_t slot, uint64_t token) {
    if (ptr == 0 || slot >= SQLPP_SNAP_SLOTS) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    SqlppSnapSlot *sl = &s->snap_slots[slot];
    if (__atomic_load_n(&sl->active, __ATOMIC_ACQUIRE) == 0) return -1;
    if (__atomic_load_n(&sl->token, __ATOMIC_ACQUIRE) != token) return -1;
    snap_slot_clear(s, slot);
    return 0;
}
uint64_t sqlpp_shm_snap_min_active(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t best = 0;
    for (uint64_t i = 0; i < SQLPP_SNAP_SLOTS; ++i) {
        SqlppSnapSlot *sl = &s->snap_slots[i];
        if (__atomic_load_n(&sl->active, __ATOMIC_ACQUIRE) == 0) continue;
        uint32_t owner = __atomic_load_n(&sl->owner, __ATOMIC_ACQUIRE);
        if (sqlpp_pid_dead(owner)) { snap_slot_clear(s, i); continue; }
        uint64_t txid = __atomic_load_n(&sl->txid, __ATOMIC_ACQUIRE);
        if (best == 0 || txid < best) best = txid;
    }
    return best;
}
uint64_t sqlpp_shm_snap_any_active(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    for (uint64_t i = 0; i < SQLPP_SNAP_SLOTS; ++i) {
        SqlppSnapSlot *sl = &s->snap_slots[i];
        if (__atomic_load_n(&sl->active, __ATOMIC_ACQUIRE) == 0) continue;
        uint32_t owner = __atomic_load_n(&sl->owner, __ATOMIC_ACQUIRE);
        if (sqlpp_pid_dead(owner)) { snap_slot_clear(s, i); continue; }
        return 1;
    }
    return 0;
}
static inline void cpu_relax(void) {
#if defined(__x86_64__) || defined(__i386__)
    __asm__ __volatile__("pause" ::: "memory");
#elif defined(__aarch64__)
    __asm__ __volatile__("yield" ::: "memory");
#else
    __sync_synchronize();
#endif
}
/* Parse state (field 3) and starttime (field 22) from a /proc/<pid>/stat
   buffer: tokens after the parenthesised comm start at field 3, so the
   starttime is token 19 in that tail. */
static int parse_stat_fields(const char *buf, char *state_out, uint64_t *start_out) {
    const char *rp = strrchr(buf, ')');
    if (rp == NULL) return 0;
    const char *p = rp + 1;
    while (*p == ' ') p++;
    if (*p == '\0') return 0;
    *state_out = *p;
    for (int tok = 1; tok <= 19; ++tok) {
        while (*p && *p != ' ') p++;
        while (*p == ' ') p++;
        if (*p == '\0') return 0;
    }
    *start_out = strtoull(p, NULL, 10);
    return 1;
}
/* Dead = gone, zombie, or a different process reusing the pid (starttime
   mismatch when the caller recorded one). */
static int sqlpp_pid_dead2(uint32_t pid, uint64_t starttime) {
    if (pid == 0) return 1;
    if (kill((pid_t)pid, 0) != 0) return errno == ESRCH;
    char path[64];
    snprintf(path, sizeof(path), "/proc/%u/stat", (unsigned)pid);
    int fd = open(path, O_RDONLY);
    if (fd < 0) return errno == ENOENT;
    char buf[1024];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return 0;
    buf[n] = 0;
    char state = 0;
    uint64_t st = 0;
    if (!parse_stat_fields(buf, &state, &st)) return 0;
    if (state == 'Z' || state == 'X' || state == 'x') return 1;
    if (starttime != 0 && st != starttime) return 1;
    return 0;
}
static int sqlpp_pid_dead(uint32_t pid) { return sqlpp_pid_dead2(pid, 0); }
int32_t sqlpp_pid_alive(uint32_t pid) { return sqlpp_pid_dead(pid) ? 0 : 1; }

static inline int32_t futex_wait_ms(uint32_t *p, uint32_t val, int ms) { struct timespec ts; ts.tv_sec = ms/1000; ts.tv_nsec = (long)(ms%1000)*1000000L; return (int32_t)syscall(SYS_futex, p, FUTEX_WAIT, val, &ts, NULL, 0); }
static inline void futex_wake_one(uint32_t *p) { syscall(SYS_futex, p, FUTEX_WAKE, 1, NULL, NULL, 0); }
static inline void futex_wake_all(uint32_t *p) { syscall(SYS_futex, p, FUTEX_WAKE, 0x7fffffff, NULL, NULL, 0); }
static int32_t try_lock(SqlppShmLock *s, uint32_t pid) { uint32_t expected=0; if (__atomic_compare_exchange_n(&s->locked, &expected, 1u, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) { __atomic_store_n(&s->owner, pid, __ATOMIC_RELEASE); return 1; } return 0; }
int32_t sqlpp_shm_lock(uint64_t ptr) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint32_t pid = (uint32_t)getpid();
    for (int i = 0; i < 8192; ++i) {
        if (try_lock(s, pid)) return 0;
        cpu_relax();
    }
    int stalled = 0;
    for (;;) {
        if (try_lock(s, pid)) return 0;
        int32_t rc = futex_wait_ms(&s->locked, 1u, 10);
        if (rc == -1 && errno == ETIMEDOUT) {
            uint32_t owner = __atomic_load_n(&s->owner, __ATOMIC_ACQUIRE);
            int dead = 0;
            if (owner != 0 && owner != pid) { if (sqlpp_pid_dead(owner)) dead = 1; }
            else if (owner == 0) { stalled++; if (stalled > 1) dead = 1; }
            else stalled = 0;
            if (dead) {
                uint32_t expected = 1;
                if (__atomic_compare_exchange_n(&s->locked, &expected, 0u, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED)) {
                    __atomic_store_n(&s->owner, 0u, __ATOMIC_RELEASE);
                    futex_wake_one(&s->locked);
                }
                stalled = 0;
            } else if (owner != pid) stalled = 0;
        }
    }
}
int32_t sqlpp_shm_unlock(uint64_t ptr) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    __atomic_store_n(&s->owner, 0u, __ATOMIC_RELEASE);
    __atomic_store_n(&s->locked, 0u, __ATOMIC_RELEASE);
    futex_wake_one(&s->locked);
    return 0;
}

static uint64_t sync_max_u64(uint64_t *p, uint64_t v) {
    uint64_t cur = __atomic_load_n(p, __ATOMIC_ACQUIRE);
    for (;;) {
        if (cur >= v) return cur;
        if (__atomic_compare_exchange_n(p, &cur, v, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) return v;
    }
}
int32_t sqlpp_shm_sync_register(uint64_t ptr, uint64_t epoch, uint64_t prev_end, uint64_t end) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t cur = __atomic_load_n(&s->sync_epoch, __ATOMIC_ACQUIRE);
    if (cur != epoch) {
        __atomic_store_n(&s->sync_pending_end, end, __ATOMIC_RELAXED);
        __atomic_store_n(&s->sync_synced_end, prev_end, __ATOMIC_RELAXED);
        __atomic_store_n(&s->sync_failed, 0u, __ATOMIC_RELAXED);
        __atomic_store_n(&s->sync_leader, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&s->sync_epoch, epoch, __ATOMIC_RELEASE);
        __atomic_add_fetch(&s->sync_seq, 1u, __ATOMIC_RELEASE);
        futex_wake_all(&s->sync_seq);
    } else {
        sync_max_u64(&s->sync_pending_end, end);
    }
    return 0;
}
uint64_t sqlpp_shm_sync_seq(uint64_t ptr) {
    if (ptr == 0) return 0;
    return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->sync_seq, __ATOMIC_ACQUIRE);
}
int32_t sqlpp_shm_sync_status(uint64_t ptr, uint64_t epoch, uint64_t end) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    if (__atomic_load_n(&s->sync_epoch, __ATOMIC_ACQUIRE) != epoch) return 0;
    if (__atomic_load_n(&s->sync_failed, __ATOMIC_ACQUIRE) != 0) return 2;
    if (__atomic_load_n(&s->sync_synced_end, __ATOMIC_ACQUIRE) >= end) return 0;
    return 1;
}
int32_t sqlpp_shm_sync_claim(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint32_t pid = (uint32_t)getpid();
    for (;;) {
        uint32_t old = __atomic_load_n(&s->sync_leader, __ATOMIC_ACQUIRE);
        if (old == 0u) {
            uint32_t exp = 0u;
            if (__atomic_compare_exchange_n(&s->sync_leader, &exp, pid, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) return 1;
            continue;
        }
        if (old == pid) return 0;
        if (sqlpp_pid_dead(old)) {
            uint32_t exp = old;
            if (__atomic_compare_exchange_n(&s->sync_leader, &exp, pid, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) return 1;
            continue;
        }
        return 0;
    }
}
uint64_t sqlpp_shm_sync_target(uint64_t ptr, uint64_t epoch) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    if (__atomic_load_n(&s->sync_epoch, __ATOMIC_ACQUIRE) != epoch) return 0;
    return __atomic_load_n(&s->sync_pending_end, __ATOMIC_ACQUIRE);
}
int32_t sqlpp_shm_sync_done(uint64_t ptr, uint64_t epoch, uint64_t end) {
    if (ptr == 0) return 1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    if (__atomic_load_n(&s->sync_epoch, __ATOMIC_ACQUIRE) != epoch) return 1;
    sync_max_u64(&s->sync_synced_end, end);
    uint64_t pend = __atomic_load_n(&s->sync_pending_end, __ATOMIC_ACQUIRE);
    uint64_t done = __atomic_load_n(&s->sync_synced_end, __ATOMIC_ACQUIRE);
    if (pend <= done) {
        uint32_t pid = (uint32_t)getpid();
        uint32_t exp = pid;
        __atomic_compare_exchange_n(&s->sync_leader, &exp, 0u, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED);
        __atomic_add_fetch(&s->sync_seq, 1u, __ATOMIC_RELEASE);
        futex_wake_all(&s->sync_seq);
        return 1;
    }
    __atomic_add_fetch(&s->sync_seq, 1u, __ATOMIC_RELEASE);
    futex_wake_all(&s->sync_seq);
    return 0;
}
int32_t sqlpp_shm_sync_fail(uint64_t ptr, uint64_t epoch) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    if (__atomic_load_n(&s->sync_epoch, __ATOMIC_ACQUIRE) == epoch) {
        __atomic_store_n(&s->sync_failed, 1u, __ATOMIC_RELEASE);
        uint32_t pid = (uint32_t)getpid();
        uint32_t exp = pid;
        __atomic_compare_exchange_n(&s->sync_leader, &exp, 0u, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED);
        __atomic_add_fetch(&s->sync_seq, 1u, __ATOMIC_RELEASE);
        futex_wake_all(&s->sync_seq);
    }
    return 0;
}
int32_t sqlpp_shm_sync_complete_all(uint64_t ptr, uint64_t epoch, uint64_t end) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    if (__atomic_load_n(&s->sync_epoch, __ATOMIC_ACQUIRE) == epoch) {
        sync_max_u64(&s->sync_pending_end, end);
        sync_max_u64(&s->sync_synced_end, end);
        __atomic_store_n(&s->sync_failed, 0u, __ATOMIC_RELEASE);
        __atomic_store_n(&s->sync_leader, 0u, __ATOMIC_RELEASE);
        __atomic_add_fetch(&s->sync_seq, 1u, __ATOMIC_RELEASE);
        futex_wake_all(&s->sync_seq);
    }
    return 0;
}
int32_t sqlpp_shm_sync_wait(uint64_t ptr, uint32_t seq, int ms) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    int32_t rc = futex_wait_ms(&s->sync_seq, seq, ms);
    if (rc == -1 && (errno == ETIMEDOUT || errno == EAGAIN)) return 0;
    return rc == 0 ? 0 : -1;
}

uint64_t sqlpp_unix_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL;
}
uint64_t sqlpp_random_u64(void) {
    uint64_t v = 0;
    unsigned char *p = (unsigned char *)&v;
    size_t got = 0;
    while (got < sizeof(v)) {
        ssize_t n = getrandom(p + got, sizeof(v) - got, 0);
        if (n > 0) { got += (size_t)n; continue; }
        int fd = open("/dev/urandom", O_RDONLY);
        if (fd >= 0) {
            ssize_t r = read(fd, p + got, sizeof(v) - got);
            close(fd);
            if (r > 0) { got += (size_t)r; continue; }
        }
        struct timespec ts;
        clock_gettime(CLOCK_REALTIME, &ts);
        v ^= ((uint64_t)ts.tv_nsec << 32) ^ (uint64_t)ts.tv_sec ^ ((uint64_t)getpid() << 16) ^ (uint64_t)got;
        got = sizeof(v);
    }
    return v;
}
static uint64_t uuid_v7_last_ms = 0;
static uint32_t uuid_v7_seq = 0;
static volatile int uuid_v7_lock = 0;
uint64_t sqlpp_uuid_v7_hi(void) {
    while (__atomic_test_and_set(&uuid_v7_lock, __ATOMIC_ACQUIRE)) { }
    uint64_t ms = sqlpp_unix_ms();
    if (ms < uuid_v7_last_ms) ms = uuid_v7_last_ms;
    if (ms == uuid_v7_last_ms) {
        if (uuid_v7_seq < 4095) {
            uuid_v7_seq++;
        } else {
            ms++;
            uuid_v7_seq = (uint32_t)(sqlpp_random_u64() & 0x7ffULL);
        }
    } else {
        uuid_v7_seq = (uint32_t)(sqlpp_random_u64() & 0x7ffULL);
    }
    uuid_v7_last_ms = ms;
    uint64_t seq = (uint64_t)(uuid_v7_seq & 0xfffU);
    __atomic_clear(&uuid_v7_lock, __ATOMIC_RELEASE);
    return ((ms & 0xffffffffffffULL) << 16) | (0x7ULL << 12) | seq;
}
uint64_t sqlpp_uuid_v7_lo(void) {
    uint64_t r = sqlpp_random_u64();
    return (r & 0x3fffffffffffffffULL) | 0x8000000000000000ULL;
}
uint64_t sqlpp_now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}
int32_t sqlpp_sleep_us(uint64_t us) {
    if (us == 0) return 0;
    struct timespec req, rem;
    req.tv_sec = (time_t)(us / 1000000ULL);
    req.tv_nsec = (long)((us % 1000000ULL) * 1000ULL);
    while (nanosleep(&req, &rem) == -1 && errno == EINTR) req = rem;
    return 0;
}
