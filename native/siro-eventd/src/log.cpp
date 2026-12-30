#include "eventd.hpp"

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <vector>

namespace siro {

static bool mkdir_p(const std::string& path) {
    if (path.empty()) {
        return false;
    }
    std::string cur;
    for (std::size_t i = 0; i < path.size(); ++i) {
        cur += path[i];
        if (path[i] == '/' || i + 1 == path.size()) {
            if (cur.size() > 1 && cur.back() == '/') {
                cur.pop_back();
            }
            if (cur != "/" && ::mkdir(cur.c_str(), 0750) != 0 && errno != EEXIST) {
                return false;
            }
            if (path[i] == '/' && (i + 1 == path.size() || cur.back() != '/')) {
                if (i + 1 != path.size()) {
                    cur += '/';
                }
            }
        }
    }
    return true;
}

EventLog::EventLog(Config cfg) : cfg_(std::move(cfg)) {}

EventLog::~EventLog() {
    if (fd_ >= 0) {
        ::close(fd_);
    }
}

bool EventLog::open() {
    if (!mkdir_p(cfg_.data_dir + "/events") || !mkdir_p(cfg_.data_dir + "/frames")) {
        return false;
    }
    return open_new_file();
}

bool EventLog::open_new_file() {
    if (fd_ >= 0) {
        ::fsync(fd_);
        ::close(fd_);
        fd_ = -1;
    }
    current_path_ = cfg_.data_dir + "/events/events-" + utc_now_iso() + "-" + new_id() + ".jsonl";
    for (char& c : current_path_) {
        if (c == ':') {
            c = '-';
        }
    }
    fd_ = ::open(current_path_.c_str(), O_CREAT | O_APPEND | O_WRONLY, 0640);
    current_bytes_ = 0;
    return fd_ >= 0;
}

bool EventLog::append(const EventRecord& rec) {
    std::lock_guard<std::mutex> lock(mu_);
    if (fd_ < 0 && !open_new_file()) {
        dropped_.fetch_add(1);
        return false;
    }
    ++seq_;
    std::string session = rec.session_id.empty() ? cfg_.session_id : rec.session_id;
    std::string payload = rec.payload_json.empty() ? "{}" : rec.payload_json;
    std::string line = "{";
    line += "\"schema_version\":1,";
    line += "\"seq\":" + std::to_string(seq_) + ",";
    line += "\"event_id\":\"" + json_escape(new_id()) + "\",";
    line += "\"type\":\"" + json_escape(rec.type) + "\",";
    line += "\"source\":\"" + json_escape(rec.source) + "\",";
    line += "\"session_id\":\"" + json_escape(session) + "\",";
    if (rec.intent_id.empty()) {
        line += "\"intent_id\":null,";
    } else {
        line += "\"intent_id\":\"" + json_escape(rec.intent_id) + "\",";
    }
    line += "\"mono_ns\":" + std::to_string(mono_ns()) + ",";
    line += "\"wall_time\":\"" + utc_now_iso() + "\",";
    line += "\"payload\":" + payload;
    line += "}\n";
    const char* data = line.data();
    std::size_t left = line.size();
    while (left > 0) {
        ssize_t n = ::write(fd_, data, left);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            dropped_.fetch_add(1);
            return false;
        }
        data += n;
        left -= static_cast<std::size_t>(n);
    }
    current_bytes_ += line.size();
    ++written_;
    if (current_bytes_ >= cfg_.max_file_bytes) {
        open_new_file();
        enforce_retention();
    }
    return true;
}

void EventLog::rotate_if_needed() {
    std::lock_guard<std::mutex> lock(mu_);
    if (current_bytes_ >= cfg_.max_file_bytes) {
        open_new_file();
    }
    enforce_retention();
}

static void collect_files(const std::string& dir, std::vector<std::pair<std::string, std::uint64_t>>* out) {
    DIR* d = opendir(dir.c_str());
    if (!d) {
        return;
    }
    while (dirent* ent = readdir(d)) {
        if (ent->d_name[0] == '.') {
            continue;
        }
        std::string path = dir + "/" + ent->d_name;
        struct stat st {};
        if (stat(path.c_str(), &st) != 0) {
            continue;
        }
        if (S_ISDIR(st.st_mode)) {
            collect_files(path, out);
        } else if (S_ISREG(st.st_mode)) {
            out->push_back({path, static_cast<std::uint64_t>(st.st_mtime)});
        }
    }
    closedir(d);
}

std::uint64_t EventLog::directory_bytes() const {
    std::vector<std::pair<std::string, std::uint64_t>> files;
    collect_files(cfg_.data_dir + "/events", &files);
    collect_files(cfg_.data_dir + "/frames", &files);
    std::uint64_t total = 0;
    for (const auto& item : files) {
        struct stat st {};
        if (stat(item.first.c_str(), &st) == 0) {
            total += static_cast<std::uint64_t>(st.st_size);
        }
    }
    return total;
}

void EventLog::enforce_retention() {
    std::vector<std::pair<std::string, std::uint64_t>> files;
    collect_files(cfg_.data_dir + "/events", &files);
    collect_files(cfg_.data_dir + "/frames", &files);
    std::sort(files.begin(), files.end(), [](const auto& a, const auto& b) { return a.second < b.second; });
    std::uint64_t total = directory_bytes();
    for (const auto& item : files) {
        if (total <= cfg_.max_total_bytes) {
            break;
        }
        if (item.first.find("/latest.") != std::string::npos) {
            continue;
        }
        if (item.first == current_path_) {
            continue;
        }
        struct stat st {};
        if (stat(item.first.c_str(), &st) != 0) {
            continue;
        }
        if (::unlink(item.first.c_str()) == 0) {
            total -= static_cast<std::uint64_t>(st.st_size);
        }
    }
}

bool write_file_atomic(const std::string& path, const std::uint8_t* data, std::size_t n) {
    std::string tmp = path + ".tmp";
    int fd = ::open(tmp.c_str(), O_CREAT | O_TRUNC | O_WRONLY, 0640);
    if (fd < 0) {
        return false;
    }
    std::size_t left = n;
    const std::uint8_t* p = data;
    while (left > 0) {
        ssize_t w = ::write(fd, p, left);
        if (w < 0) {
            if (errno == EINTR) {
                continue;
            }
            ::close(fd);
            ::unlink(tmp.c_str());
            return false;
        }
        p += w;
        left -= static_cast<std::size_t>(w);
    }
    ::fsync(fd);
    ::close(fd);
    if (::rename(tmp.c_str(), path.c_str()) != 0) {
        ::unlink(tmp.c_str());
        return false;
    }
    return true;
}

}  // namespace siro
