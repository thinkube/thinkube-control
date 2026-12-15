// Copyright Alejandro Martínez Corriá and the Thinkube contributors
// SPDX-License-Identifier: MIT

/*
 * gpu-limit-set FILE MIB: sets the GPU memory limit of a running pod's processes to MIB MiB on each GPU.
 *
 * HAMi-core keeps the limit in the file its processes share (CUDA_DEVICE_MEMORY_SHARED_CACHE), written once from
 * CUDA_DEVICE_MEMORY_LIMIT by the first process of the pod, and reads it from there at each allocation. A pod that
 * serves several models is given more memory as it loads more: this writes the new limit into that file, under the
 * lock HAMi-core takes on it. When no process has written the file yet, it is written here as HAMi-core writes it,
 * with the new limit, so that the processes that start later keep to it.
 *
 * Built against the header of the HAMi-core commit the image loads (Containerfile), so that the file's layout is
 * the library's; a file of another version is refused.
 */

#include "multiprocess/multiprocess_memory_limit.h"

FILE *fp1 = NULL;
int g_log_level = 0;

static int fail(const char *what, const char *path) {
    fprintf(stderr, "gpu-limit-set: %s %s: %s\n", what, path, strerror(errno));
    return 1;
}

int main(int argc, char **argv) {
    if (argc != 3) {
        fprintf(stderr, "usage: gpu-limit-set FILE MIB\n");
        return 2;
    }
    const char *path = argv[1];
    char *end = NULL;
    errno = 0;
    unsigned long long mib = strtoull(argv[2], &end, 10);
    if (errno != 0 || end == argv[2] || *end != '\0' || mib == 0 || argv[2][0] == '-') {
        fprintf(stderr, "gpu-limit-set: MIB is a whole number of MiB above 0, not %s\n", argv[2]);
        return 2;
    }
    uint64_t limit = (uint64_t)mib * 1024 * 1024;

    int fd = open(path, O_RDWR | O_CREAT, 0666);
    if (fd == -1)
        return fail("cannot open", path);
    // The file's size, as HAMi-core gives it
    if (lseek(fd, SHARED_REGION_SIZE_MAGIC, SEEK_SET) != (off_t)SHARED_REGION_SIZE_MAGIC || write(fd, "\0", 1) != 1)
        return fail("cannot size", path);
    shared_region_t *region = (shared_region_t *)mmap(NULL, SHARED_REGION_SIZE_MAGIC, PROT_READ | PROT_WRITE,
                                                      MAP_SHARED, fd, 0);
    if (region == MAP_FAILED)
        return fail("cannot map", path);
    if (lseek(fd, 0, SEEK_SET) != 0 || lockf(fd, F_LOCK, SHARED_REGION_SIZE_MAGIC) != 0)
        return fail("cannot lock", path);

    int i;
    if (atomic_load_explicit(&region->initialized_flag, memory_order_acquire) != MULTIPROCESS_SHARED_REGION_MAGIC_FLAG) {
        // As HAMi-core's try_create_shrreg writes it, for a pod that sets no SM limit and no task priority
        region->major_version = MAJOR_VERSION;
        region->minor_version = MINOR_VERSION;
        for (i = 0; i < CUDA_DEVICE_MAX_COUNT; ++i) {
            region->limit[i] = limit;
            region->sm_limit[i] = 100;
        }
        if (sem_init(&region->sem, 1, 1) != 0 || sem_init(&region->sem_postinit, 1, 1) != 0)
            return fail("cannot make the semaphores of", path);
        atomic_store_explicit(&region->sm_init_flag, 0, memory_order_relaxed);
        atomic_store_explicit(&region->utilization_switch, 1, memory_order_relaxed);
        atomic_store_explicit(&region->recent_kernel, 2, memory_order_relaxed);
        atomic_store_explicit(&region->proc_num, 0, memory_order_relaxed);
        atomic_store_explicit(&region->last_kernel_time, (uint64_t)time(NULL), memory_order_relaxed);
        region->priority = 1;
        atomic_thread_fence(memory_order_release);
        atomic_store_explicit(&region->initialized_flag, MULTIPROCESS_SHARED_REGION_MAGIC_FLAG, memory_order_release);
    } else {
        if (region->major_version != MAJOR_VERSION || region->minor_version != MINOR_VERSION) {
            fprintf(stderr, "gpu-limit-set: %s is of HAMi-core %u.%u, this tool is of %d.%d\n", path,
                    region->major_version, region->minor_version, MAJOR_VERSION, MINOR_VERSION);
            return 1;
        }
        for (i = 0; i < CUDA_DEVICE_MAX_COUNT; ++i)
            region->limit[i] = limit;
    }
    if (msync(region, SHARED_REGION_SIZE_MAGIC, MS_SYNC) != 0)
        return fail("cannot write", path);
    if (lseek(fd, 0, SEEK_SET) != 0 || lockf(fd, F_ULOCK, SHARED_REGION_SIZE_MAGIC) != 0)
        return fail("cannot unlock", path);
    printf("the GPU memory limit of %s is %llu MiB on each GPU\n", path, mib);
    return 0;
}
