// Single-pass, metadata-only disk usage for Linux. Only the requested root
// may be a mount. Never open user files, follow links, or descend into mounts.
#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <fcntl.h>
#include <memory>
#include <new>
#include <stdexcept>
#include <signal.h>
#include <string>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <unordered_set>
#include <vector>
#if __has_include(<linux/openat2.h>)
#include <linux/openat2.h>
#else
struct open_how { uint64_t flags, mode, resolve; };
constexpr uint64_t RESOLVE_NO_XDEV=1, RESOLVE_NO_SYMLINKS=4, RESOLVE_BENEATH=8;
#endif
#ifndef SYS_openat2
#if defined(__x86_64__)
#define SYS_openat2 437
#else
#error "openat2 number required"
#endif
#endif

namespace {
struct Entry {
    ino_t ino;
    std::string name;
};
struct CloseDir { void operator()(DIR *p) const { closedir(p); } };
using Directory = std::unique_ptr<DIR,CloseDir>;
using Bytes = uint64_t;
std::unordered_set<ino_t> links;
int limit;
bool incomplete = false;
bool emit_mtime = false;

constexpr int max_depth = 512;
constexpr Bytes block_size = 512;
constexpr Bytes max_report = 8ULL << 20;
Bytes reported = 0;

// Mount IDs also distinguish bind-mounted files on the same filesystem.
// On older kernels keep st_dev checks and openat2(NO_XDEV) for directories.
struct Metadata {
    uint64_t inode;
    uint64_t blocks;
    uint64_t links;
    bool directory;
};
bool same_mount(int fd, const char *name, const struct stat &here,
                [[maybe_unused]] uint64_t mount_id, Metadata &meta) {
    constexpr int flags = AT_SYMLINK_NOFOLLOW | AT_NO_AUTOMOUNT;
#if defined(STATX_MNT_ID) && defined(SYS_statx)
    if (mount_id) {
        struct statx result{};
        constexpr unsigned fields = STATX_MNT_ID | STATX_INO | STATX_BLOCKS |
                                    STATX_NLINK | STATX_TYPE;
        if (syscall(SYS_statx, fd, name, flags, fields, &result) != 0) {
            if (errno != ENOENT) incomplete = true;
            return false;
        }
        if ((result.stx_mask & fields) != fields) {
            incomplete = true;
            return false;
        }
        if (result.stx_mnt_id != mount_id) return false;
        meta = {result.stx_ino, result.stx_blocks, result.stx_nlink, S_ISDIR(result.stx_mode)};
        return true;
    }
#endif
    struct stat st{};
    if (fstatat(fd, name, &st, flags) != 0) {
        if (errno != ENOENT) incomplete = true;
        return false;
    }
    if (st.st_dev != here.st_dev) return false;
    meta = {st.st_ino, Bytes(st.st_blocks), st.st_nlink, S_ISDIR(st.st_mode)};
    return true;
}

uint64_t root_mount([[maybe_unused]] int fd) {
#if defined(STATX_MNT_ID) && defined(SYS_statx)
    struct statx st{};
    if (!syscall(SYS_statx, fd, "", AT_EMPTY_PATH, STATX_MNT_ID, &st) &&
        (st.stx_mask & STATX_MNT_ID)) return st.stx_mnt_id;
#endif
    return 0;
}

void report(Bytes total, const std::string &display, time_t mtime) {
    // The parent buffers this stream. Refuse partial or unbounded summaries.
    reported += display.size() + 44; // two 64-bit fields plus delimiters
    if (reported > max_report) throw std::length_error("directory summary too large");
    const auto value = static_cast<unsigned long long>(total);
    const int result = emit_mtime
        ? printf("%llu\t%lld\t%s%c", value, static_cast<long long>(mtime), display.c_str(), 0)
        : printf("%llu\t%s%c", value, display.c_str(), 0);
    if (result < 0) incomplete = true;
}

Directory open_dir(int parent, const char *name, bool root) {
    open_how how{};
    how.flags = O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW | O_NOATIME;
    how.resolve = RESOLVE_NO_SYMLINKS;
    if (!root) how.resolve |= RESOLVE_NO_XDEV | RESOLVE_BENEATH;
    int fd = syscall(SYS_openat2, parent, name, &how, sizeof(how));
    if (fd == -1 && errno == EPERM) {
        // A non-privileged test account may not own the fixture.
        how.flags &= ~uint64_t(O_NOATIME);
        fd = syscall(SYS_openat2, parent, name, &how, sizeof(how));
    }
    if (fd == -1) {
        if (root || (errno != EXDEV && errno != ENOENT && errno != ENOTDIR && errno != ELOOP))
            incomplete = true;
        return {};
    }
    Directory dir(fdopendir(fd));
    if (!dir) { close(fd); incomplete = true; }
    return dir;
}

Bytes walk(Directory dir, int depth, const std::string &display, uint64_t mount_id) {
    const int fd = dirfd(dir.get());
    struct stat here{};
    if (fstat(fd, &here) != 0) { incomplete = true; return 0; }
    Bytes total = Bytes(here.st_blocks) * block_size;
    if (depth > max_depth) { incomplete = true; return total; }
    std::vector<Entry> entries;
    for (;;) {
        errno = 0;
        auto *de = readdir(dir.get());
        if (!de) {
            if (errno) incomplete = true;
            break;
        }
        if (!strcmp(de->d_name, ".") || !strcmp(de->d_name, "..")) continue;
        entries.push_back({de->d_ino, de->d_name});
    }
    // ext4 hashed directory order scatters inode-table lookups on spinning disks.
    std::sort(entries.begin(), entries.end(), [](const Entry& x, const Entry& y){
        return x.ino < y.ino || (x.ino == y.ino && x.name < y.name);
    });
    size_t pending = 0;
    for (auto &item : entries) {
        Metadata meta{};
        if (!same_mount(fd, item.name.c_str(), here, mount_id, meta)) continue;
        if (meta.directory) {
            if (&entries[pending] != &item) entries[pending] = std::move(item);
            ++pending;
        } else if (meta.links <= 1 || links.insert(meta.inode).second) {
            total += meta.blocks * block_size;
        }
    }
    entries.resize(pending);
    if (entries.capacity() > pending * 4 + 256) entries.shrink_to_fit();
    for (const auto &item : entries) {
        auto child = open_dir(fd, item.name.c_str(), false);
        if (!child) continue;
        total += walk(std::move(child), depth + 1,
                      depth < limit ? display + "/" + item.name : std::string{}, mount_id);
    }
    if (depth <= limit) report(total, display, here.st_mtime);
    return total;
}
}

int main(int argc, char **argv) {
    emit_mtime = argc == 4 && !strcmp(argv[3], "--mtime");
    if ((argc != 3 && !emit_mtime) || (strcmp(argv[1],"1") && strcmp(argv[1],"2")) || argv[2][0] != '/') return 2;
    limit = atoi(argv[1]);
    if (prctl(PR_SET_PDEATHSIG,SIGKILL) || getppid() == 1) return 2;
    const rlimit mem{384ULL<<20,384ULL<<20}, no_core{0,0};
    if (setrlimit(RLIMIT_CORE,&no_core) || setrlimit(RLIMIT_AS,&mem)) return 2;
    auto dir = open_dir(AT_FDCWD, argv[2], true);
    if (!dir) return 2;
    try {
        const auto mount_id = root_mount(dirfd(dir.get()));
        walk(std::move(dir), 0, argv[2], mount_id);
    } catch (const std::bad_alloc &) {
        return 1;
    } catch (const std::length_error &) {
        return 1;
    }
    return fflush(stdout) || incomplete ? 1 : 0;
}
