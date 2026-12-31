#if defined(_WIN32)
#define WIN32_LEAN_AND_MEAN
#ifndef _WIN32_WINNT
#define _WIN32_WINNT 0x0602
#endif
#include <windows.h>
#include <bcrypt.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <errno.h>
#else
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
#include <sys/vfs.h>
#endif
typedef struct {
    uint32_t active;
    uint32_t owner;
    uint64_t txid;
    uint64_t token;
} SqlppSnapSlot;
#define SQLPP_RING_CAP 256
#define SQLPP_RING_MAX_PAGES 4
typedef struct {
    uint64_t txid;
    uint64_t new_pages;
    uint64_t page_count;
    uint64_t pages[SQLPP_RING_MAX_PAGES];
    uint64_t offsets[SQLPP_RING_MAX_PAGES];
    uint64_t lane_ids[SQLPP_RING_MAX_PAGES];
    uint64_t crcs[SQLPP_RING_MAX_PAGES];
} SqlppRingEntry;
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
    /* v7: replaces the unused rejected FIFO ticket fields at the same offset
       (layout size unchanged): global bytes staged into lane files since the
       last checkpoint, reset on checkpoint. */
    uint64_t lane_bytes_total;
    uint64_t snap_epochs_hi[16128];
    SqlppSnapSlot snap_slots[16384];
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
    /* --- v4 additions (append-only; offsets above unchanged) ---
       Lock-free snapshot slot control words (generation + owner + state) and
       the checkpoint transition marker checked by lock-free read fast paths.
       The old 24-byte SqlppSnapSlot records remain the payload arrays. */
    uint64_t ckpt_state;
    uint64_t snap_ctrl[16384];
    /* --- v5 additions (append-only; offsets above unchanged) ---
       Fixed-size ring mirroring recent committed WAL-index entries so a
       committing engine can refresh its in-memory version index from shm
       without any file syscalls (page_count <= 4; larger commits fall back
       to the WAL-index file). */
    SqlppRingEntry ring[SQLPP_RING_CAP];
    /* --- v6: seqlock around the published (last_txid, wal_end) frontier --- */
    uint64_t pub_seq;
} SqlppShmLock;
#define SQLPP_SHM_MAGIC 0x38504c505053484dULL
#define SQLPP_SHM_LEN 1260000ULL
_Static_assert(sizeof(SqlppShmLock) <= SQLPP_SHM_LEN, "SqlppShmLock exceeds SQLPP_SHM_LEN");
#define SQLPP_SNAP_SLOTS 16384
#define SQLPP_FREE_CAP 65536ULL
#define SQLPP_FREE_RET_CAP 4096ULL
/* PackBits-style RLE codec for 4096-byte page payloads (memory only; no I/O).
   Returns encoded length (>=0) or -1 when output does not fit. */
int64_t sqlpp_page_encode(const uint8_t *src, size_t src_len, uint8_t *dst, size_t dst_len) {
    if (src_len != 4096 || dst_len < 4160) return -1;
    size_t i = 0, o = 0;
    while (i < src_len) {
        size_t run = 1;
        while (i + run < src_len && run < 128 && src[i + run] == src[i]) ++run;
        if (run >= 3) {
            if (o + 2 > dst_len) return -1;
            dst[o++] = (uint8_t)(127 + run); /* 0x80 | (run - 1) */
            dst[o++] = src[i];
            i += run;
        } else {
            size_t start = i;
            size_t lit = 0;
            while (i < src_len && lit < 128) {
                if (i + 2 < src_len && src[i] == src[i + 1] && src[i] == src[i + 2]) break;
                ++i;
                ++lit;
            }
            if (lit == 0) {
                if (o + 2 > dst_len) return -1;
                dst[o++] = 0;
                dst[o++] = src[i++];
            } else {
                if (o + 1 + lit > dst_len) return -1;
                dst[o++] = (uint8_t)(lit - 1);
                memcpy(dst + o, src + start, lit);
                o += lit;
            }
        }
    }
    return (int64_t)o;
}
int32_t sqlpp_page_decode(const uint8_t *src, size_t src_len, uint8_t *dst, size_t dst_len) {
    if (dst_len < 4096) return -1;
    size_t pos = 0, at = 0;
    while (pos < src_len) {
        uint8_t ctrl = src[pos++];
        size_t len = (size_t)(ctrl & 0x7fu) + 1;
        if (at + len > 4096) return -1;
        if ((ctrl & 0x80u) != 0) {
            if (pos >= src_len) return -1;
            uint8_t v = src[pos++];
            memset(dst + at, v, len);
        } else {
            if (pos + len > src_len) return -1;
            memcpy(dst + at, src + pos, len);
            pos += len;
        }
        at += len;
    }
    return at == 4096 ? 0 : -1;
}
#if defined(_WIN32)
typedef struct {
    uint64_t ptr;
    HANDLE lock_ev;
    HANDLE sync_ev;
} SqlppWinWait;
#define SQLPP_WIN_WAIT_MAX 512
static SqlppWinWait sqlpp_win_waits[SQLPP_WIN_WAIT_MAX];
static SRWLOCK sqlpp_win_wait_lock = SRWLOCK_INIT;
static uint64_t sqlpp_win_path_hash(const wchar_t *path) {
    uint64_t h = 1469598103934665603ULL;
    const unsigned char *p = (const unsigned char *)path;
    while (*p != 0) {
        h ^= (uint64_t)(*p++);
        h *= 1099511628211ULL;
    }
    return h;
}
static void sqlpp_win_wait_closed(HANDLE h) { if (h != NULL && h != INVALID_HANDLE_VALUE) CloseHandle(h); }
static HANDLE sqlpp_win_make_event(const wchar_t *path, int sync) {
    uint64_t h = sqlpp_win_path_hash(path);
    wchar_t name[80];
    if (sync) swprintf(name, 80, L"Local\\SqlppS_%016llx", (unsigned long long)h);
    else swprintf(name, 80, L"Local\\SqlppL_%016llx", (unsigned long long)h);
    return CreateEventW(NULL, FALSE, FALSE, name);
}
static int sqlpp_win_wait_register(uint64_t ptr, HANDLE lock_ev, HANDLE sync_ev) {
    int ok = 0;
    AcquireSRWLockExclusive(&sqlpp_win_wait_lock);
    for (size_t i = 0; i < SQLPP_WIN_WAIT_MAX; ++i) {
        if (sqlpp_win_waits[i].ptr == ptr) {
            sqlpp_win_waits[i].lock_ev = lock_ev;
            sqlpp_win_waits[i].sync_ev = sync_ev;
            ok = 1;
            break;
        }
        if (sqlpp_win_waits[i].ptr == 0) {
            sqlpp_win_waits[i].ptr = ptr;
            sqlpp_win_waits[i].lock_ev = lock_ev;
            sqlpp_win_waits[i].sync_ev = sync_ev;
            ok = 1;
            break;
        }
    }
    ReleaseSRWLockExclusive(&sqlpp_win_wait_lock);
    return ok;
}
static void sqlpp_win_wait_unregister(uint64_t ptr) {
    if (ptr == 0) return;
    AcquireSRWLockExclusive(&sqlpp_win_wait_lock);
    for (size_t i = 0; i < SQLPP_WIN_WAIT_MAX; ++i) {
        if (sqlpp_win_waits[i].ptr == ptr) {
            HANDLE lev = sqlpp_win_waits[i].lock_ev;
            HANDLE sev = sqlpp_win_waits[i].sync_ev;
            sqlpp_win_waits[i].ptr = 0;
            sqlpp_win_waits[i].lock_ev = NULL;
            sqlpp_win_waits[i].sync_ev = NULL;
            ReleaseSRWLockExclusive(&sqlpp_win_wait_lock);
            sqlpp_win_wait_closed(lev);
            sqlpp_win_wait_closed(sev);
            return;
        }
    }
    ReleaseSRWLockExclusive(&sqlpp_win_wait_lock);
}
static HANDLE sqlpp_win_wait_get(uint64_t ptr, int sync) {
    HANDLE out = NULL;
    AcquireSRWLockShared(&sqlpp_win_wait_lock);
    for (size_t i = 0; i < SQLPP_WIN_WAIT_MAX; ++i) {
        if (sqlpp_win_waits[i].ptr == ptr) {
            out = sync ? sqlpp_win_waits[i].sync_ev : sqlpp_win_waits[i].lock_ev;
            break;
        }
        if (sqlpp_win_waits[i].ptr == 0) break;
    }
    ReleaseSRWLockShared(&sqlpp_win_wait_lock);
    return out;
}
static int32_t sqlpp_win_event_wait(uint64_t ptr, int sync, DWORD ms) {
    HANDLE ev = sqlpp_win_wait_get(ptr, sync);
    if (ev == NULL) {
        if (ms > 0) Sleep(ms);
        errno = ETIMEDOUT;
        return -1;
    }
    DWORD rc = WaitForSingleObject(ev, ms);
    if (rc == WAIT_OBJECT_0) return 0;
    errno = (rc == WAIT_TIMEOUT) ? ETIMEDOUT : EIO;
    return -1;
}
static void sqlpp_win_event_set(uint64_t ptr, int sync) {
    HANDLE ev = sqlpp_win_wait_get(ptr, sync);
    if (ev != NULL) SetEvent(ev);
}
uint64_t sqlpp_shm_map(int32_t fd, uint64_t len) { (void)fd; (void)len; return 0; }
#else
uint64_t sqlpp_shm_map(int32_t fd, uint64_t len) { if (fd < 0) return 0; if (len < SQLPP_SHM_LEN) len = SQLPP_SHM_LEN; void *p = mmap(NULL, (size_t)len, PROT_READ|PROT_WRITE, MAP_SHARED, fd, 0); if (p == MAP_FAILED) return 0; return (uint64_t)(uintptr_t)p; }
#endif
int32_t sqlpp_shm_unmap(uint64_t ptr, uint64_t len) {
    if (ptr == 0) return 0;
#if defined(_WIN32)
    (void)len;
    sqlpp_win_wait_unregister(ptr);
    return UnmapViewOfFile((LPCVOID)(uintptr_t)ptr) ? 0 : -1;
#else
    if (len < SQLPP_SHM_LEN) len = SQLPP_SHM_LEN;
    munmap((void *)(uintptr_t)ptr, (size_t)len);
    return 0;
#endif
}
#if defined(_WIN32)
uint64_t sqlpp_shm_map_path(const uint8_t *path, size_t path_len, uint64_t len) {
    if (path == NULL || path_len == 0) return 0;
    if (len < SQLPP_SHM_LEN) len = SQLPP_SHM_LEN;
    int wlen = MultiByteToWideChar(CP_UTF8, 0, (const char *)path, (int)path_len, NULL, 0);
    if (wlen <= 0) return 0;
    wchar_t *wpath = (wchar_t *)malloc(((size_t)wlen + 1) * sizeof(wchar_t));
    if (wpath == NULL) return 0;
    if (MultiByteToWideChar(CP_UTF8, 0, (const char *)path, (int)path_len, wpath, wlen) != wlen) {
        free(wpath);
        return 0;
    }
    wpath[wlen] = 0;
    HANDLE hf = CreateFileW(wpath, GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL, NULL);
    if (hf == INVALID_HANDLE_VALUE) { free(wpath); return 0; }
    wchar_t final_path[4096];
    DWORD flen = GetFinalPathNameByHandleW(hf, final_path, 4096, FILE_NAME_NORMALIZED);
    const wchar_t *key_path = (flen > 0 && flen < 4096) ? final_path : wpath;
    HANDLE hm = CreateFileMappingW(hf, NULL, PAGE_READWRITE,
        (DWORD)(len >> 32), (DWORD)(len & 0xffffffffULL), NULL);
    CloseHandle(hf);
    if (hm == NULL) { free(wpath); return 0; }
    void *view = MapViewOfFile(hm, FILE_MAP_ALL_ACCESS, 0, 0, (SIZE_T)len);
    CloseHandle(hm);
    if (view == NULL) { free(wpath); return 0; }
    uint64_t ptr = (uint64_t)(uintptr_t)view;
    HANDLE lock_ev = sqlpp_win_make_event(key_path, 0);
    HANDLE sync_ev = sqlpp_win_make_event(key_path, 1);
    free(wpath);
    if (lock_ev != NULL && sync_ev != NULL) {
        if (!sqlpp_win_wait_register(ptr, lock_ev, sync_ev)) {
            sqlpp_win_wait_closed(lock_ev);
            sqlpp_win_wait_closed(sync_ev);
        }
    } else {
        sqlpp_win_wait_closed(lock_ev);
        sqlpp_win_wait_closed(sync_ev);
    }
    return ptr;
}
#else
uint64_t sqlpp_shm_map_path(const uint8_t *path, size_t path_len, uint64_t len) {
    if (path == NULL || path_len == 0) return 0;
    if (len < SQLPP_SHM_LEN) len = SQLPP_SHM_LEN;
    char *p = (char *)malloc(path_len + 1);
    if (p == NULL) return 0;
    memcpy(p, path, path_len);
    p[path_len] = 0;
    int fd = open(p, O_RDWR);
    free(p);
    if (fd < 0) return 0;
    void *view = mmap(NULL, (size_t)len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (view == MAP_FAILED) return 0;
    return (uint64_t)(uintptr_t)view;
}
#endif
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
uint64_t sqlpp_shm_lane_bytes(uint64_t ptr) {
    if (ptr == 0) return 0;
    return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->lane_bytes_total, __ATOMIC_ACQUIRE);
}
uint64_t sqlpp_shm_lane_add(uint64_t ptr, uint64_t bytes) {
    if (ptr == 0) return 0;
    return __atomic_add_fetch(&((SqlppShmLock *)(uintptr_t)ptr)->lane_bytes_total, bytes, __ATOMIC_RELEASE);
}
int32_t sqlpp_shm_lane_set(uint64_t ptr, uint64_t bytes) {
    if (ptr == 0) return -1;
    __atomic_store_n(&((SqlppShmLock *)(uintptr_t)ptr)->lane_bytes_total, bytes, __ATOMIC_RELEASE);
    return 0;
}
int32_t sqlpp_shm_gc_done(uint64_t ptr, uint64_t expected) {
    if (ptr == 0) return 0;
    uint64_t exp = expected;
    return __atomic_compare_exchange_n(&((SqlppShmLock *)(uintptr_t)ptr)->gc_limit, &exp, 0ULL, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED) ? 1 : 0;
}
static int sqlpp_pid_dead(uint32_t pid);
static inline int32_t futex_wait_ms(uint32_t *p, uint32_t val, int ms);
static inline void futex_wake_all(uint32_t *p);
static inline void cpu_relax(void);
uint64_t sqlpp_now_ns(void);
static inline uint32_t sqlpp_self_pid(void) {
#if defined(_WIN32)
    return (uint32_t)GetCurrentProcessId();
#else
    return (uint32_t)getpid();
#endif
}
static inline uint64_t *snap_epoch_ptr(SqlppShmLock *s, uint64_t slot) {
    return slot < 256 ? &s->snap_epochs[slot] : &s->snap_epochs_hi[slot - 256];
}
/* Lock-free snapshot slot control: bits 0-1 state (0 free, 1 active,
   2 transition), bits 2-33 owner pid, bits 34-63 claim generation.
   Payload (`snap_slots[i]`) is written only while state==2 and published by
   the SEQ_CST store of state==1; readers re-validate the control word after
   reading payload. Every mutation is a single CAS transition, so a crashed
   process can be reclaimed without leaving the slot stuck. */
#define SQLPP_SNAP_STATE_FREE 0U
#define SQLPP_SNAP_STATE_ACTIVE 1U
#define SQLPP_SNAP_STATE_BUSY 2U
#define SQLPP_SNAP_GEN_MASK 0x3fffffffU
static inline uint64_t snap_ctrl_pack(uint32_t gen, uint32_t pid, uint32_t state) {
    return (((uint64_t)(gen & SQLPP_SNAP_GEN_MASK)) << 34) | (((uint64_t)pid) << 2) | (uint64_t)(state & 3U);
}
static inline uint32_t snap_ctrl_state(uint64_t c) { return (uint32_t)(c & 3ULL); }
static inline uint32_t snap_ctrl_pid(uint64_t c) { return (uint32_t)((c >> 2) & 0xffffffffULL); }
static inline uint32_t snap_ctrl_gen(uint64_t c) { return (uint32_t)((c >> 34) & SQLPP_SNAP_GEN_MASK); }
static inline uint32_t snap_next_gen(uint64_t c) { return (snap_ctrl_gen(c) + 1U) & SQLPP_SNAP_GEN_MASK; }
static int snap_pid_dead_owner(uint32_t owner) {
    if (owner == 0) return 1;
    if (owner == (uint32_t)sqlpp_self_pid()) return 0;
    return sqlpp_pid_dead(owner);
}
static void snap_clear_payload(SqlppShmLock *s, uint64_t slot) {
    SqlppSnapSlot *sl = &s->snap_slots[slot];
    __atomic_store_n(snap_epoch_ptr(s, slot), 0ULL, __ATOMIC_RELAXED);
    __atomic_store_n(&sl->owner, 0u, __ATOMIC_RELAXED);
    __atomic_store_n(&sl->txid, 0ULL, __ATOMIC_RELAXED);
    __atomic_store_n(&sl->token, 0ULL, __ATOMIC_RELAXED);
    __atomic_store_n(&sl->active, 0u, __ATOMIC_RELAXED);
}
/* Take a dead owner's active/transition slot to free. Returns 1 if claimed. */
static int snap_reclaim_dead(SqlppShmLock *s, uint64_t slot, uint64_t ctrl) {
    uint32_t mypid = (uint32_t)sqlpp_self_pid();
    uint32_t gen = snap_next_gen(ctrl);
    uint64_t busy = snap_ctrl_pack(gen, mypid, SQLPP_SNAP_STATE_BUSY);
    uint64_t expected = ctrl;
    if (!__atomic_compare_exchange_n(&s->snap_ctrl[slot], &expected, busy, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)) return 0;
    snap_clear_payload(s, slot);
    __atomic_store_n(&s->snap_ctrl[slot], snap_ctrl_pack(gen, 0u, SQLPP_SNAP_STATE_FREE), __ATOMIC_SEQ_CST);
    return 1;
}
static int snap_claim_slot(SqlppShmLock *s, uint64_t slot, uint64_t epoch, uint64_t txid, uint64_t token, uint64_t pid, int allow_dead) {
    for (int attempt = 0; attempt < 8; ++attempt) {
        uint64_t ctrl = __atomic_load_n(&s->snap_ctrl[slot], __ATOMIC_SEQ_CST);
        uint32_t state = snap_ctrl_state(ctrl);
        uint32_t owner = snap_ctrl_pid(ctrl);
        int eligible = 0;
        if (state == SQLPP_SNAP_STATE_FREE) eligible = 1;
        else if (allow_dead && (state == SQLPP_SNAP_STATE_ACTIVE || state == SQLPP_SNAP_STATE_BUSY) && snap_pid_dead_owner(owner)) eligible = 1;
        if (!eligible) return 0;
        uint32_t gen = snap_next_gen(ctrl);
        uint32_t mypid = (uint32_t)pid;
        uint64_t busy = snap_ctrl_pack(gen, mypid, SQLPP_SNAP_STATE_BUSY);
        uint64_t expected = ctrl;
        if (!__atomic_compare_exchange_n(&s->snap_ctrl[slot], &expected, busy, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)) continue;
        SqlppSnapSlot *sl = &s->snap_slots[slot];
        __atomic_store_n(&sl->owner, mypid, __ATOMIC_RELAXED);
        __atomic_store_n(&sl->txid, txid, __ATOMIC_RELAXED);
        __atomic_store_n(&sl->token, token, __ATOMIC_RELAXED);
        __atomic_store_n(snap_epoch_ptr(s, slot), epoch, __ATOMIC_RELAXED);
        __atomic_store_n(&sl->active, 1u, __ATOMIC_RELAXED);
        __atomic_store_n(&s->snap_ctrl[slot], snap_ctrl_pack(gen, mypid, SQLPP_SNAP_STATE_ACTIVE), __ATOMIC_SEQ_CST);
        return 1;
    }
    return 0;
}
static uint64_t snap_claim_scan(SqlppShmLock *s, uint64_t hint, uint64_t epoch, uint64_t txid, uint64_t token, uint64_t pid) {
    if (hint < SQLPP_SNAP_SLOTS) {
        if (snap_claim_slot(s, hint, epoch, txid, token, pid, 1)) return hint;
    }
    for (uint64_t i = 0; i < SQLPP_SNAP_SLOTS; ++i) {
        if (snap_claim_slot(s, i, epoch, txid, token, pid, 0)) return i;
    }
    for (uint64_t i = 0; i < SQLPP_SNAP_SLOTS; ++i) {
        if (snap_claim_slot(s, i, epoch, txid, token, pid, 1)) return i;
    }
    return UINT64_MAX;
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
    for (uint64_t i = 0; i < SQLPP_SNAP_SLOTS; ++i) {
        for (int attempt = 0; attempt < 8; ++attempt) {
            uint64_t ctrl = __atomic_load_n(&s->snap_ctrl[i], __ATOMIC_SEQ_CST);
            uint32_t state = snap_ctrl_state(ctrl);
            if (state == SQLPP_SNAP_STATE_FREE) break;
            uint32_t owner = snap_ctrl_pid(ctrl);
            if (snap_pid_dead_owner(owner)) { if (snap_reclaim_dead(s, i, ctrl)) break; continue; }
            if (state == SQLPP_SNAP_STATE_BUSY) break; /* not yet published / released */
            uint64_t ep = __atomic_load_n(snap_epoch_ptr(s, i), __ATOMIC_RELAXED);
            __atomic_thread_fence(__ATOMIC_SEQ_CST);
            uint64_t c2 = __atomic_load_n(&s->snap_ctrl[i], __ATOMIC_SEQ_CST);
            if (c2 != ctrl) continue;
            if (ep != 0 && (best == 0 || ep < best)) best = ep;
            break;
        }
    }
    return best;
}
int32_t sqlpp_shm_pub_set(uint64_t ptr, uint64_t last_txid, uint64_t wal_end) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t seq = __atomic_load_n(&s->pub_seq, __ATOMIC_RELAXED);
    __atomic_store_n(&s->pub_seq, seq + 1ULL, __ATOMIC_RELEASE);
    __atomic_store_n(&s->pub_wal_end, wal_end, __ATOMIC_RELAXED);
    __atomic_store_n(&s->pub_last_txid, last_txid, __ATOMIC_RELAXED);
    __atomic_store_n(&s->pub_seq, seq + 2ULL, __ATOMIC_RELEASE);
    return 0;
}
uint64_t sqlpp_shm_pub_seq(uint64_t ptr) { if (ptr == 0) return 0; return __atomic_load_n(&((SqlppShmLock *)(uintptr_t)ptr)->pub_seq, __ATOMIC_ACQUIRE); }
int32_t sqlpp_shm_pub_read(uint64_t ptr, uint8_t *out, size_t out_len) {
    if (ptr == 0 || out_len < 16) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    for (int i = 0; i < 16; ++i) {
        uint64_t s1 = __atomic_load_n(&s->pub_seq, __ATOMIC_ACQUIRE);
        if (s1 & 1ULL) continue;
        uint64_t l = __atomic_load_n(&s->pub_last_txid, __ATOMIC_ACQUIRE);
        uint64_t w = __atomic_load_n(&s->pub_wal_end, __ATOMIC_ACQUIRE);
        uint64_t s2 = __atomic_load_n(&s->pub_seq, __ATOMIC_ACQUIRE);
        if (s1 == s2 && (s2 & 1ULL) == 0) {
            memcpy(out, &l, 8);
            memcpy(out + 8, &w, 8);
            return 1;
        }
    }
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
/* Claim a snapshot slot (hint tried first, then full scan; second pass
   reclaims dead-owner slots). Lock-free: safe to call with or without the
   shared main lock. Returns the slot index or UINT64_MAX when every slot is
   owned by a live process. */
uint64_t sqlpp_shm_snap_claim(uint64_t ptr, uint64_t hint, uint64_t epoch, uint64_t txid, uint64_t token, uint64_t pid) {
    if (ptr == 0) return UINT64_MAX;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    return snap_claim_scan(s, hint, epoch, txid, token, pid);
}
static int snap_release_internal(SqlppShmLock *s, uint64_t slot, uint64_t token, uint32_t expected_owner) {
    for (int attempt = 0; attempt < 8; ++attempt) {
        uint64_t ctrl = __atomic_load_n(&s->snap_ctrl[slot], __ATOMIC_SEQ_CST);
        if (snap_ctrl_state(ctrl) != SQLPP_SNAP_STATE_ACTIVE) return -1;
        if (snap_ctrl_pid(ctrl) != expected_owner) return -1;
        SqlppSnapSlot *sl = &s->snap_slots[slot];
        uint64_t tok = __atomic_load_n(&sl->token, __ATOMIC_RELAXED);
        __atomic_thread_fence(__ATOMIC_SEQ_CST);
        uint64_t c2 = __atomic_load_n(&s->snap_ctrl[slot], __ATOMIC_SEQ_CST);
        if (c2 != ctrl) continue;
        if (tok != token) return -1;
        uint32_t gen = snap_next_gen(ctrl);
        uint64_t busy = snap_ctrl_pack(gen, expected_owner, SQLPP_SNAP_STATE_BUSY);
        uint64_t expected = ctrl;
        if (!__atomic_compare_exchange_n(&s->snap_ctrl[slot], &expected, busy, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)) continue;
        snap_clear_payload(s, slot);
        __atomic_store_n(&s->snap_ctrl[slot], snap_ctrl_pack(gen, 0u, SQLPP_SNAP_STATE_FREE), __ATOMIC_SEQ_CST);
        return 0;
    }
    return -1;
}
int32_t sqlpp_shm_snap_release(uint64_t ptr, uint64_t slot, uint64_t token) {
    if (ptr == 0 || slot >= SQLPP_SNAP_SLOTS) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    return snap_release_internal(s, slot, token, (uint32_t)sqlpp_self_pid());
}
uint64_t sqlpp_shm_snap_min_active(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t best = 0;
    for (uint64_t i = 0; i < SQLPP_SNAP_SLOTS; ++i) {
        for (int attempt = 0; attempt < 8; ++attempt) {
            uint64_t ctrl = __atomic_load_n(&s->snap_ctrl[i], __ATOMIC_SEQ_CST);
            uint32_t state = snap_ctrl_state(ctrl);
            if (state == SQLPP_SNAP_STATE_FREE) break;
            uint32_t owner = snap_ctrl_pid(ctrl);
            if (snap_pid_dead_owner(owner)) { if (snap_reclaim_dead(s, i, ctrl)) break; continue; }
            if (state == SQLPP_SNAP_STATE_BUSY) break; /* transition; not a readable snapshot yet */
            SqlppSnapSlot *sl = &s->snap_slots[i];
            uint64_t txid = __atomic_load_n(&sl->txid, __ATOMIC_RELAXED);
            __atomic_thread_fence(__ATOMIC_SEQ_CST);
            uint64_t c2 = __atomic_load_n(&s->snap_ctrl[i], __ATOMIC_SEQ_CST);
            if (c2 != ctrl) continue;
            if (best == 0 || txid < best) best = txid;
            break;
        }
    }
    return best;
}
uint64_t sqlpp_shm_snap_any_active(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    for (uint64_t i = 0; i < SQLPP_SNAP_SLOTS; ++i) {
        for (int attempt = 0; attempt < 8; ++attempt) {
            uint64_t ctrl = __atomic_load_n(&s->snap_ctrl[i], __ATOMIC_SEQ_CST);
            uint32_t state = snap_ctrl_state(ctrl);
            if (state == SQLPP_SNAP_STATE_FREE) break;
            uint32_t owner = snap_ctrl_pid(ctrl);
            if (snap_pid_dead_owner(owner)) { if (snap_reclaim_dead(s, i, ctrl)) break; continue; }
            /* A live BUSY slot is a claim/release in progress: conservatively
               report active (rebuild_shm_free_stack and similar callers must
               not proceed while a lock-free claim may be publishing). */
            if (state == SQLPP_SNAP_STATE_BUSY) return 1;
            uint64_t c2 = __atomic_load_n(&s->snap_ctrl[i], __ATOMIC_SEQ_CST);
            if (c2 != ctrl) continue;
            return 1;
        }
    }
    return 0;
}
/* Fast-path claim used by lock-free readers/writers: claims a slot and then
   validates that no checkpoint transition is in progress and the epoch did
   not advance. Returns UINT64_MAX when no slot is free (Busy) and
   UINT64_MAX-1 when the claim raced a checkpoint/epoch change (retry via the
   locked path); the slot is released before returning the latter. */
uint64_t sqlpp_shm_snap_claim_safe(uint64_t ptr, uint64_t hint, uint64_t epoch, uint64_t txid, uint64_t token, uint64_t pid) {
    if (ptr == 0) return UINT64_MAX;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t slot = snap_claim_scan(s, hint, epoch, txid, token, pid);
    if (slot == UINT64_MAX) return UINT64_MAX;
    __atomic_thread_fence(__ATOMIC_SEQ_CST);
    uint64_t ck = __atomic_load_n(&s->ckpt_state, __ATOMIC_SEQ_CST);
    int ckpt_busy = 0;
    if (ck != 0) {
        uint32_t ck_owner = (uint32_t)(ck >> 32);
        if (!snap_pid_dead_owner(ck_owner)) ckpt_busy = 1;
    }
    uint64_t cur_epoch = __atomic_load_n(&s->epoch, __ATOMIC_SEQ_CST);
    if (ckpt_busy || cur_epoch != epoch) {
        (void)snap_release_internal(s, slot, token, (uint32_t)pid);
        return UINT64_MAX - 1ULL;
    }
    return slot;
}
int32_t sqlpp_shm_ckpt_begin(uint64_t ptr) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t state = (((uint64_t)(uint32_t)sqlpp_self_pid()) << 32) | 1ULL;
    __atomic_store_n(&s->ckpt_state, state, __ATOMIC_SEQ_CST);
    return 0;
}
int32_t sqlpp_shm_ckpt_end(uint64_t ptr) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    __atomic_store_n(&s->ckpt_state, 0ULL, __ATOMIC_SEQ_CST);
    return 0;
}
uint64_t sqlpp_shm_ckpt_active(uint64_t ptr) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint64_t state = __atomic_load_n(&s->ckpt_state, __ATOMIC_SEQ_CST);
    if (state == 0) return 0;
    uint32_t owner = (uint32_t)(state >> 32);
    if (snap_pid_dead_owner(owner)) return 0;
    return 1;
}
/* --- v5 commit ring --- */
uint64_t sqlpp_shm_ring_begin(uint64_t ptr, uint64_t txid, uint64_t new_pages, uint64_t count) {
    if (ptr == 0 || count > SQLPP_RING_MAX_PAGES) return UINT64_MAX;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    SqlppRingEntry *e = &s->ring[txid % SQLPP_RING_CAP];
    __atomic_store_n(&e->txid, 0ULL, __ATOMIC_RELEASE);
    __atomic_store_n(&e->new_pages, new_pages, __ATOMIC_RELAXED);
    __atomic_store_n(&e->page_count, count, __ATOMIC_RELAXED);
    for (uint64_t i = 0; i < SQLPP_RING_MAX_PAGES; ++i) {
        __atomic_store_n(&e->pages[i], 0ULL, __ATOMIC_RELAXED);
        __atomic_store_n(&e->offsets[i], 0ULL, __ATOMIC_RELAXED);
        __atomic_store_n(&e->lane_ids[i], 0ULL, __ATOMIC_RELAXED);
        __atomic_store_n(&e->crcs[i], 0ULL, __ATOMIC_RELAXED);
    }
    return txid % SQLPP_RING_CAP;
}
int32_t sqlpp_shm_ring_set(uint64_t ptr, uint64_t slot, uint64_t field, uint64_t idx, uint64_t val) {
    if (ptr == 0 || slot >= SQLPP_RING_CAP || idx >= SQLPP_RING_MAX_PAGES) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    SqlppRingEntry *e = &s->ring[slot];
    switch (field) {
        case 3: __atomic_store_n(&e->pages[idx], val, __ATOMIC_RELAXED); break;
        case 4: __atomic_store_n(&e->offsets[idx], val, __ATOMIC_RELAXED); break;
        case 5: __atomic_store_n(&e->lane_ids[idx], val, __ATOMIC_RELAXED); break;
        case 6: __atomic_store_n(&e->crcs[idx], val, __ATOMIC_RELAXED); break;
        default: return -1;
    }
    return 0;
}
int32_t sqlpp_shm_ring_commit(uint64_t ptr, uint64_t slot, uint64_t txid) {
    if (ptr == 0 || slot >= SQLPP_RING_CAP) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    __atomic_store_n(&s->ring[slot].txid, txid, __ATOMIC_RELEASE);
    return 0;
}
uint64_t sqlpp_shm_ring_get(uint64_t ptr, uint64_t txid, uint64_t field, uint64_t idx) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    SqlppRingEntry *e = &s->ring[txid % SQLPP_RING_CAP];
    if (__atomic_load_n(&e->txid, __ATOMIC_ACQUIRE) != txid) return 0;
    switch (field) {
        case 0: return 1;
        case 1: return __atomic_load_n(&e->new_pages, __ATOMIC_RELAXED);
        case 2: return __atomic_load_n(&e->page_count, __ATOMIC_RELAXED);
        case 3: return idx < SQLPP_RING_MAX_PAGES ? __atomic_load_n(&e->pages[idx], __ATOMIC_RELAXED) : 0;
        case 4: return idx < SQLPP_RING_MAX_PAGES ? __atomic_load_n(&e->offsets[idx], __ATOMIC_RELAXED) : 0;
        case 5: return idx < SQLPP_RING_MAX_PAGES ? __atomic_load_n(&e->lane_ids[idx], __ATOMIC_RELAXED) : 0;
        case 6: return idx < SQLPP_RING_MAX_PAGES ? __atomic_load_n(&e->crcs[idx], __ATOMIC_RELAXED) : 0;
        default: return 0;
    }
}
int32_t sqlpp_shm_ring_publish(uint64_t ptr, uint64_t txid, uint64_t new_pages, uint64_t count,
                               uint64_t p0, uint64_t o0, uint64_t l0, uint64_t c0,
                               uint64_t p1, uint64_t o1, uint64_t l1, uint64_t c1,
                               uint64_t p2, uint64_t o2, uint64_t l2, uint64_t c2,
                               uint64_t p3, uint64_t o3, uint64_t l3, uint64_t c3) {
    if (ptr == 0 || count > SQLPP_RING_MAX_PAGES) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    SqlppRingEntry *e = &s->ring[txid % SQLPP_RING_CAP];
    __atomic_store_n(&e->txid, 0ULL, __ATOMIC_RELEASE);
    __atomic_store_n(&e->new_pages, new_pages, __ATOMIC_RELAXED);
    __atomic_store_n(&e->page_count, count, __ATOMIC_RELAXED);
    uint64_t ps[4] = {p0, p1, p2, p3};
    uint64_t os[4] = {o0, o1, o2, o3};
    uint64_t ls[4] = {l0, l1, l2, l3};
    uint64_t cs[4] = {c0, c1, c2, c3};
    for (uint64_t i = 0; i < SQLPP_RING_MAX_PAGES; ++i) {
        __atomic_store_n(&e->pages[i], i < count ? ps[i] : 0ULL, __ATOMIC_RELAXED);
        __atomic_store_n(&e->offsets[i], i < count ? os[i] : 0ULL, __ATOMIC_RELAXED);
        __atomic_store_n(&e->lane_ids[i], i < count ? ls[i] : 0ULL, __ATOMIC_RELAXED);
        __atomic_store_n(&e->crcs[i], i < count ? cs[i] : 0ULL, __ATOMIC_RELAXED);
    }
    __atomic_store_n(&e->txid, txid, __ATOMIC_RELEASE);
    return 0;
}
int64_t sqlpp_shm_ring_get_entry(uint64_t ptr, uint64_t txid, uint8_t *out, size_t out_len) {
    if (ptr == 0 || out_len < 144) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    SqlppRingEntry *e = &s->ring[txid % SQLPP_RING_CAP];
    if (__atomic_load_n(&e->txid, __ATOMIC_ACQUIRE) != txid) return 0;
    uint64_t vals[18];
    vals[0] = __atomic_load_n(&e->new_pages, __ATOMIC_RELAXED);
    vals[1] = __atomic_load_n(&e->page_count, __ATOMIC_RELAXED);
    for (uint64_t k = 0; k < SQLPP_RING_MAX_PAGES; ++k) {
        vals[2 + k * 4] = __atomic_load_n(&e->pages[k], __ATOMIC_RELAXED);
        vals[3 + k * 4] = __atomic_load_n(&e->offsets[k], __ATOMIC_RELAXED);
        vals[4 + k * 4] = __atomic_load_n(&e->lane_ids[k], __ATOMIC_RELAXED);
        vals[5 + k * 4] = __atomic_load_n(&e->crcs[k], __ATOMIC_RELAXED);
    }
    memcpy(out, vals, sizeof(vals));
    return 1;
}
static inline void cpu_relax(void) {
#if defined(_WIN32)
    YieldProcessor();
#elif defined(__x86_64__) || defined(__i386__)
    __asm__ __volatile__("pause" ::: "memory");
#elif defined(__aarch64__)
    __asm__ __volatile__("yield" ::: "memory");
#else
    __sync_synchronize();
#endif
}
#if defined(_WIN32)
static int sqlpp_pid_dead2(uint32_t pid, uint64_t starttime) {
    (void)starttime;
    if (pid == 0) return 1;
    if (pid == sqlpp_self_pid()) return 0;
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, (DWORD)pid);
    if (h == NULL) {
        DWORD err = GetLastError();
        if (err == ERROR_INVALID_PARAMETER) return 1;
        return 0;
    }
    DWORD code = 0;
    BOOL ok = GetExitCodeProcess(h, &code);
    CloseHandle(h);
    if (!ok) return 1;
    return code == STILL_ACTIVE ? 0 : 1;
}
static int sqlpp_pid_dead(uint32_t pid) { return sqlpp_pid_dead2(pid, 0); }
int32_t sqlpp_pid_alive(uint32_t pid) { return sqlpp_pid_dead(pid) ? 0 : 1; }
static inline int32_t futex_wait_ms(uint32_t *p, uint32_t val, int ms) {
    (void)p; (void)val;
    if (ms > 0) Sleep((DWORD)ms);
    errno = ETIMEDOUT;
    return -1;
}
static inline void futex_wake_one(uint32_t *p) { (void)p; }
static inline void futex_wake_all(uint32_t *p) { (void)p; }
#else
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
#endif
static inline void sync_wake_all(uint64_t ptr, SqlppShmLock *s) {
#if defined(_WIN32)
    (void)s;
    sqlpp_win_event_set(ptr, 1);
#else
    (void)ptr;
    futex_wake_all(&s->sync_seq);
#endif
}
static int32_t try_lock(SqlppShmLock *s, uint32_t pid) { uint32_t expected=0; if (__atomic_compare_exchange_n(&s->locked, &expected, 1u, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) { __atomic_store_n(&s->owner, pid, __ATOMIC_RELEASE); return 1; } return 0; }
int32_t sqlpp_shm_lock(uint64_t ptr) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    uint32_t pid = (uint32_t)sqlpp_self_pid();
    for (int i = 0; i < 2048; ++i) {
        if (try_lock(s, pid)) return 0;
        cpu_relax();
    }
    int stalled = 0;
    for (;;) {
        if (try_lock(s, pid)) return 0;
#if defined(_WIN32)
        int32_t rc = sqlpp_win_event_wait(ptr, 0, 10);
#else
        int32_t rc = futex_wait_ms(&s->locked, 1u, 10);
#endif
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
#if defined(_WIN32)
    sqlpp_win_event_set(ptr, 0);
#else
    futex_wake_one(&s->locked);
#endif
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
        sync_wake_all(ptr, s);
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
    uint32_t pid = (uint32_t)sqlpp_self_pid();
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
        uint32_t pid = (uint32_t)sqlpp_self_pid();
        uint32_t exp = pid;
        __atomic_compare_exchange_n(&s->sync_leader, &exp, 0u, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED);
        __atomic_add_fetch(&s->sync_seq, 1u, __ATOMIC_RELEASE);
        sync_wake_all(ptr, s);
        return 1;
    }
    __atomic_add_fetch(&s->sync_seq, 1u, __ATOMIC_RELEASE);
    sync_wake_all(ptr, s);
    return 0;
}
int32_t sqlpp_shm_sync_fail(uint64_t ptr, uint64_t epoch) {
    if (ptr == 0) return -1;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
    if (__atomic_load_n(&s->sync_epoch, __ATOMIC_ACQUIRE) == epoch) {
        __atomic_store_n(&s->sync_failed, 1u, __ATOMIC_RELEASE);
        uint32_t pid = (uint32_t)sqlpp_self_pid();
        uint32_t exp = pid;
        __atomic_compare_exchange_n(&s->sync_leader, &exp, 0u, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED);
        __atomic_add_fetch(&s->sync_seq, 1u, __ATOMIC_RELEASE);
        sync_wake_all(ptr, s);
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
        sync_wake_all(ptr, s);
    }
    return 0;
}
int32_t sqlpp_shm_sync_wait(uint64_t ptr, uint32_t seq, int ms) {
    if (ptr == 0) return 0;
    SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr;
#if defined(_WIN32)
    ULONGLONG start = GetTickCount64();
    for (;;) {
        if (__atomic_load_n(&s->sync_seq, __ATOMIC_ACQUIRE) != seq) return 0;
        if (ms <= 0) return 0;
        ULONGLONG elapsed = GetTickCount64() - start;
        if (elapsed >= (ULONGLONG)ms) return 0;
        int remain = ms - (int)elapsed;
        (void)sqlpp_win_event_wait(ptr, 1, (DWORD)remain);
    }
#else
    int32_t rc = futex_wait_ms(&s->sync_seq, seq, ms);
    if (rc == -1 && (errno == ETIMEDOUT || errno == EAGAIN)) return 0;
    return rc == 0 ? 0 : -1;
#endif
}

uint64_t sqlpp_unix_ms(void) {
#if defined(_WIN32)
    FILETIME ft;
    GetSystemTimePreciseAsFileTime(&ft);
    ULARGE_INTEGER u;
    u.LowPart = ft.dwLowDateTime;
    u.HighPart = ft.dwHighDateTime;
    if (u.QuadPart < 116444736000000000ULL) return 0;
    return (u.QuadPart - 116444736000000000ULL) / 10000ULL;
#else
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL;
#endif
}
uint64_t sqlpp_random_u64(void) {
    uint64_t v = 0;
#if defined(_WIN32)
    if (BCryptGenRandom(NULL, (PUCHAR)&v, (ULONG)sizeof(v), BCRYPT_USE_SYSTEM_PREFERRED_RNG) == 0) return v;
    v = (sqlpp_unix_ms() << 16) ^ (uint64_t)sqlpp_self_pid();
    return v;
#else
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
        v ^= ((uint64_t)ts.tv_nsec << 32) ^ (uint64_t)ts.tv_sec ^ ((uint64_t)sqlpp_self_pid() << 16) ^ (uint64_t)got;
        got = sizeof(v);
    }
    return v;
#endif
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
#if defined(_WIN32)
    LARGE_INTEGER freq, ctr;
    if (!QueryPerformanceFrequency(&freq) || freq.QuadPart <= 0) return 0;
    if (!QueryPerformanceCounter(&ctr)) return 0;
    uint64_t f = (uint64_t)freq.QuadPart;
    uint64_t c = (uint64_t)ctr.QuadPart;
    return (c / f) * 1000000000ULL + ((c % f) * 1000000000ULL) / f;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
#endif
}
int32_t sqlpp_sleep_us(uint64_t us) {
    if (us == 0) return 0;
#if defined(_WIN32)
    uint64_t ms = (us + 999ULL) / 1000ULL;
    if (ms > 0x7fffffffULL) ms = 0x7fffffffULL;
    Sleep((DWORD)ms);
    return 0;
#else
    struct timespec req, rem;
    req.tv_sec = (time_t)(us / 1000000ULL);
    req.tv_nsec = (long)((us % 1000000ULL) * 1000ULL);
    while (nanosleep(&req, &rem) == -1 && errno == EINTR) req = rem;
    return 0;
#endif
}
int32_t sqlpp_fd_is_memory(int32_t fd) {
#if defined(_WIN32)
    (void)fd;
    return 0;
#else
    struct statfs st;
    if (fd < 0) return 0;
    if (fstatfs(fd, &st) != 0) return 0;
    if (st.f_type == 0x01021994 || st.f_type == 0x858458f6) return 1; /* tmpfs, ramfs */
    return 0;
#endif
}
