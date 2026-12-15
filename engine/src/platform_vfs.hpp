#pragma once

#include "../third_party/miniaudio.h"
#include <algorithm>
#include <cerrno>
#include <cstring>
#include <new>
#include <string>

#if defined(_WIN32)
  #ifndef WIN32_LEAN_AND_MEAN
    #define WIN32_LEAN_AND_MEAN
  #endif
  #ifndef NOMINMAX
    #define NOMINMAX
  #endif
  #include <windows.h>
#else
  #include <fcntl.h>
  #include <sys/stat.h>
  #include <unistd.h>
#endif

namespace sin_dsp {

/*
 * Cross-platform read-only VFS for miniaudio.
 *
 * On Windows, files are explicitly opened with
 *   FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
 * so active disk-streaming multitrack sessions NEVER block GAIA or external tools
 * from renaming, moving, or deleting files (eliminating WinError 32 file-lock bugs).
 */
struct ShareSafeVfs {
    ma_vfs_callbacks cb;
    bool nocache_reads = false;

#if !defined(_WIN32)
    struct PosixBufferedFile {
        static constexpr size_t kBufSize = 512 * 1024; // 512 KB aligned read buffer
        int fd = -1;
        off_t file_size = 0;
        off_t cursor = 0;
        off_t buf_start = 0;
        size_t buf_len = 0;
        uint8_t buf[kBufSize];
    };
#endif

#if defined(_WIN32)
    static std::wstring normalize_win_long_path(const wchar_t* raw_path) {
        if (!raw_path || raw_path[0] == L'\0') return {};
        std::wstring path(raw_path);
        if (path.size() >= 240 &&
            path.rfind(L"\\\\?\\", 0) != 0 &&
            path.rfind(L"\\\\.\\", 0) != 0) {
            if (path.rfind(L"\\\\", 0) == 0) {
                path = L"\\\\?\\UNC\\" + path.substr(2);
            } else {
                path = L"\\\\?\\" + path;
            }
        }
        return path;
    }

    static bool is_transient_win_open_error(DWORD err) noexcept {
        return err == ERROR_SHARING_VIOLATION
            || err == ERROR_LOCK_VIOLATION
            || err == ERROR_ACCESS_DENIED
            || err == ERROR_BUSY
            || err == ERROR_NOT_READY
            || err == ERROR_DEV_NOT_EXIST;
    }

    static ma_result map_win_open_error(DWORD err) noexcept {
        if (err == ERROR_ACCESS_DENIED || err == ERROR_SHARING_VIOLATION) {
            return MA_ACCESS_DENIED;
        }
        if (err == ERROR_FILE_NOT_FOUND || err == ERROR_PATH_NOT_FOUND) {
            return MA_DOES_NOT_EXIST;
        }
        return MA_IO_ERROR;
    }

    static ma_result open_win_path(const wchar_t* raw_wpath, ma_vfs_file* pFile) {
        std::wstring wpath = normalize_win_long_path(raw_wpath);
        if (wpath.empty()) return MA_INVALID_ARGS;
        HANDLE h = INVALID_HANDLE_VALUE;
        DWORD last_err = ERROR_SUCCESS;
        for (int attempt = 0; attempt < 3; ++attempt) {
            h = CreateFileW(
                wpath.c_str(),
                GENERIC_READ,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                nullptr,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL | FILE_FLAG_SEQUENTIAL_SCAN,
                nullptr
            );
            if (h != INVALID_HANDLE_VALUE) {
                *pFile = static_cast<ma_vfs_file>(h);
                return MA_SUCCESS;
            }
            last_err = GetLastError();
            if (!is_transient_win_open_error(last_err) || attempt == 2) {
                break;
            }
            Sleep(15);
        }
        return map_win_open_error(last_err);
    }
#endif

    static ma_result on_open(ma_vfs* pVFS, const char* pFilePath, ma_uint32 /*openMode*/, ma_vfs_file* pFile) {
        if (!pFilePath || !pFile) return MA_INVALID_ARGS;
        *pFile = nullptr;
#if defined(_WIN32)
        (void)pVFS;
        int wlen = MultiByteToWideChar(CP_UTF8, 0, pFilePath, -1, nullptr, 0);
        if (wlen <= 0) return MA_INVALID_ARGS;
        wchar_t stack_buf[512];
        wchar_t* wpath = stack_buf;
        wchar_t* heap_buf = nullptr;
        if (wlen > 512) {
            heap_buf = new (std::nothrow) wchar_t[static_cast<size_t>(wlen)];
            if (!heap_buf) return MA_OUT_OF_MEMORY;
            wpath = heap_buf;
        }
        MultiByteToWideChar(CP_UTF8, 0, pFilePath, -1, wpath, wlen);
        ma_result res = open_win_path(wpath, pFile);
        delete[] heap_buf;
        return res;
#else
        int fd = ::open(pFilePath, O_RDONLY);
        if (fd < 0) return MA_DOES_NOT_EXIST;
        struct stat st{};
        if (::fstat(fd, &st) != 0) {
            ::close(fd);
            return MA_IO_ERROR;
        }
#if defined(__APPLE__)
        const auto* self = reinterpret_cast<const ShareSafeVfs*>(pVFS);
        if (self && self->nocache_reads) {
            ::fcntl(fd, F_NOCACHE, 1);
        } else {
            ::fcntl(fd, F_RDAHEAD, 1);
        }
#else
        (void)pVFS;
#endif
        auto* hf = new (std::nothrow) PosixBufferedFile();
        if (!hf) {
            ::close(fd);
            return MA_OUT_OF_MEMORY;
        }
        hf->fd = fd;
        hf->file_size = st.st_size;
        *pFile = reinterpret_cast<ma_vfs_file>(hf);
        return MA_SUCCESS;
#endif
    }

    static ma_result on_open_w(ma_vfs* /*pVFS*/, const wchar_t* pFilePath, ma_uint32 /*openMode*/, ma_vfs_file* pFile) {
        if (!pFilePath || !pFile) return MA_INVALID_ARGS;
        *pFile = nullptr;
#if defined(_WIN32)
        return open_win_path(pFilePath, pFile);
#else
        (void)pFilePath;
        return MA_NOT_IMPLEMENTED;
#endif
    }

    static ma_result on_close(ma_vfs* /*pVFS*/, ma_vfs_file file) {
        if (!file) return MA_SUCCESS;
#if defined(_WIN32)
        CloseHandle(static_cast<HANDLE>(file));
#else
        auto* hf = reinterpret_cast<PosixBufferedFile*>(file);
        if (hf->fd >= 0) ::close(hf->fd);
        delete hf;
#endif
        return MA_SUCCESS;
    }

    static ma_result on_read(ma_vfs* /*pVFS*/, ma_vfs_file file, void* pDst, size_t sizeInBytes, size_t* pBytesRead) {
        if (pBytesRead) *pBytesRead = 0;
        if (!file || !pDst) return MA_INVALID_ARGS;
#if defined(_WIN32)
        size_t total_read = 0;
        uint8_t* dst = static_cast<uint8_t*>(pDst);
        bool retried = false;
        while (total_read < sizeInBytes) {
            DWORD chunk = static_cast<DWORD>((size_t)(sizeInBytes - total_read) > 0x40000000u ? 0x40000000u : (sizeInBytes - total_read));
            DWORD got = 0;
            if (!ReadFile(static_cast<HANDLE>(file), dst + total_read, chunk, &got, nullptr)) {
                DWORD err = GetLastError();
                if (!retried && total_read == 0 && (err == ERROR_NOT_READY || err == ERROR_IO_DEVICE || err == ERROR_SEM_TIMEOUT)) {
                    retried = true;
                    Sleep(5);
                    continue;
                }
                if (pBytesRead) *pBytesRead = total_read;
                return total_read > 0 ? MA_SUCCESS : MA_IO_ERROR;
            }
            total_read += got;
            if (got == 0) break;
        }
        if (pBytesRead) *pBytesRead = total_read;
        return total_read == 0 && sizeInBytes > 0 ? MA_AT_END : MA_SUCCESS;
#else
        auto* hf = reinterpret_cast<PosixBufferedFile*>(file);
        if (sizeInBytes == 0) return MA_SUCCESS;
        if (hf->cursor >= hf->file_size) return MA_AT_END;

        uint8_t* dst = static_cast<uint8_t*>(pDst);
        size_t total = 0;
        size_t rem = std::min<size_t>(sizeInBytes, static_cast<size_t>(hf->file_size - hf->cursor));

        while (rem > 0) {
            const off_t b_end = hf->buf_start + static_cast<off_t>(hf->buf_len);
            if (hf->cursor >= hf->buf_start && hf->cursor < b_end) {
                const size_t off_in_buf = static_cast<size_t>(hf->cursor - hf->buf_start);
                const size_t take = std::min(rem, hf->buf_len - off_in_buf);
                std::memcpy(dst, hf->buf + off_in_buf, take);
                dst += take;
                hf->cursor += static_cast<off_t>(take);
                total += take;
                rem -= take;
                continue;
            }
            if (rem >= PosixBufferedFile::kBufSize) {
                ssize_t got = 0;
                do {
                    got = ::pread(hf->fd, dst, rem, hf->cursor);
                } while (got < 0 && errno == EINTR);
                if (got < 0) {
                    if (pBytesRead) *pBytesRead = total;
                    return total > 0 ? MA_SUCCESS : MA_IO_ERROR;
                }
                if (got == 0) break;
                dst += static_cast<size_t>(got);
                hf->cursor += static_cast<off_t>(got);
                total += static_cast<size_t>(got);
                rem -= static_cast<size_t>(got);
                continue;
            }
            const off_t aligned = hf->cursor & ~static_cast<off_t>(4095);
            const size_t target_fill = std::min<size_t>(
                PosixBufferedFile::kBufSize,
                static_cast<size_t>(hf->file_size - aligned)
            );
            size_t filled = 0;
            while (filled < target_fill) {
                ssize_t got = 0;
                do {
                    got = ::pread(hf->fd, hf->buf + filled, target_fill - filled, aligned + static_cast<off_t>(filled));
                } while (got < 0 && errno == EINTR);
                if (got < 0) {
                    if (filled > 0) break;
                    if (pBytesRead) *pBytesRead = total;
                    return total > 0 ? MA_SUCCESS : MA_IO_ERROR;
                }
                if (got == 0) break;
                filled += static_cast<size_t>(got);
            }
            hf->buf_start = aligned;
            hf->buf_len = filled;
            if (filled == 0 || hf->cursor >= hf->buf_start + static_cast<off_t>(hf->buf_len)) {
                break;
            }
        }
        if (pBytesRead) *pBytesRead = total;
        return total == 0 ? MA_AT_END : MA_SUCCESS;
#endif
    }

    static ma_result on_write(ma_vfs* /*pVFS*/, ma_vfs_file /*file*/, const void* /*pSrc*/, size_t /*sizeInBytes*/, size_t* pBytesWritten) {
        if (pBytesWritten) *pBytesWritten = 0;
        return MA_ACCESS_DENIED; /* Strictly read-only! */
    }

    static ma_result on_seek(ma_vfs* /*pVFS*/, ma_vfs_file file, ma_int64 offset, ma_seek_origin origin) {
        if (!file) return MA_INVALID_ARGS;
#if defined(_WIN32)
        DWORD method = FILE_BEGIN;
        if (origin == ma_seek_origin_current) method = FILE_CURRENT;
        else if (origin == ma_seek_origin_end) method = FILE_END;
        LARGE_INTEGER li;
        li.QuadPart = offset;
        if (!SetFilePointerEx(static_cast<HANDLE>(file), li, nullptr, method)) {
            return MA_IO_ERROR;
        }
        return MA_SUCCESS;
#else
        auto* hf = reinterpret_cast<PosixBufferedFile*>(file);
        off_t target = hf->cursor;
        if (origin == ma_seek_origin_start) target = static_cast<off_t>(offset);
        else if (origin == ma_seek_origin_current) target = hf->cursor + static_cast<off_t>(offset);
        else if (origin == ma_seek_origin_end) target = hf->file_size + static_cast<off_t>(offset);
        if (target < 0) return MA_IO_ERROR;
        hf->cursor = target;
        return MA_SUCCESS;
#endif
    }

    static ma_result on_tell(ma_vfs* /*pVFS*/, ma_vfs_file file, ma_int64* pCursor) {
        if (!file || !pCursor) return MA_INVALID_ARGS;
#if defined(_WIN32)
        LARGE_INTEGER zero;
        zero.QuadPart = 0;
        LARGE_INTEGER pos;
        if (!SetFilePointerEx(static_cast<HANDLE>(file), zero, &pos, FILE_CURRENT)) {
            return MA_IO_ERROR;
        }
        *pCursor = static_cast<ma_int64>(pos.QuadPart);
        return MA_SUCCESS;
#else
        const auto* hf = reinterpret_cast<const PosixBufferedFile*>(file);
        *pCursor = static_cast<ma_int64>(hf->cursor);
        return MA_SUCCESS;
#endif
    }

    static ma_result on_info(ma_vfs* /*pVFS*/, ma_vfs_file file, ma_file_info* pInfo) {
        if (!file || !pInfo) return MA_INVALID_ARGS;
        std::memset(pInfo, 0, sizeof(*pInfo));
#if defined(_WIN32)
        LARGE_INTEGER sz;
        if (!GetFileSizeEx(static_cast<HANDLE>(file), &sz)) return MA_IO_ERROR;
        pInfo->sizeInBytes = static_cast<ma_uint64>(sz.QuadPart);
        return MA_SUCCESS;
#else
        const auto* hf = reinterpret_cast<const PosixBufferedFile*>(file);
        pInfo->sizeInBytes = static_cast<ma_uint64>(hf->file_size);
        return MA_SUCCESS;
#endif
    }

    explicit ShareSafeVfs(bool nocache = false) : nocache_reads(nocache) {
        cb.onOpen  = on_open;
        cb.onOpenW = on_open_w;
        cb.onClose = on_close;
        cb.onRead  = on_read;
        cb.onWrite = on_write;
        cb.onSeek  = on_seek;
        cb.onTell  = on_tell;
        cb.onInfo  = on_info;
    }

    ma_vfs* handle() { return reinterpret_cast<ma_vfs*>(&cb); }
};

} // namespace sin_dsp
