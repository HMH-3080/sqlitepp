#define _GNU_SOURCE
#include <stdint.h>
#include <sys/mman.h>
#include <unistd.h>
#include <errno.h>
#include <signal.h>
#include <time.h>
#include <linux/futex.h>
#include <sys/syscall.h>
typedef struct { uint64_t magic; uint32_t locked; uint32_t owner; } SqlppShmLock;
#define SQLPP_SHM_MAGIC 0x31504c505053484dULL
#define SQLPP_SHM_LEN 4096ULL
uint64_t sqlpp_shm_map(int32_t fd, uint64_t len) { if (fd < 0) return 0; if (len < SQLPP_SHM_LEN) len = SQLPP_SHM_LEN; void *p = mmap(NULL, (size_t)len, PROT_READ|PROT_WRITE, MAP_SHARED, fd, 0); if (p == MAP_FAILED) return 0; return (uint64_t)(uintptr_t)p; }
int32_t sqlpp_shm_unmap(uint64_t ptr, uint64_t len) { if (ptr == 0) return 0; if (len < SQLPP_SHM_LEN) len = SQLPP_SHM_LEN; munmap((void *)(uintptr_t)ptr, (size_t)len); return 0; }
int32_t sqlpp_shm_init(uint64_t ptr) { if (ptr == 0) return -1; SqlppShmLock *s = (SqlppShmLock *)(uintptr_t)ptr; if (__atomic_load_n(&s->magic, __ATOMIC_ACQUIRE) == SQLPP_SHM_MAGIC) return 0; __atomic_store_n(&s->locked, 0u, __ATOMIC_RELAXED); __atomic_store_n(&s->owner, 0u, __ATOMIC_RELAXED); __atomic_store_n(&s->magic, SQLPP_SHM_MAGIC, __ATOMIC_RELEASE); return 1; }
static inline void cpu_relax(void) {
#if defined(__x86_64__) || defined(__i386__)
    __asm__ __volatile__("pause" ::: "memory");
#elif defined(__aarch64__)
    __asm__ __volatile__("yield" ::: "memory");
#else
    __sync_synchronize();
#endif
}
static inline int32_t futex_wait_ms(uint32_t *p, uint32_t val, int ms) { struct timespec ts; ts.tv_sec = ms/1000; ts.tv_nsec = (long)(ms%1000)*1000000L; return (int32_t)syscall(SYS_futex, p, FUTEX_WAIT, val, &ts, NULL, 0); }
static inline void futex_wake_one(uint32_t *p) { syscall(SYS_futex, p, FUTEX_WAKE, 1, NULL, NULL, 0); }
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
            if (owner != 0 && owner != pid) { if (kill((pid_t)owner, 0) != 0 && errno == ESRCH) dead = 1; }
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
