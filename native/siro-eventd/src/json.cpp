#include "eventd.hpp"

#include <cctype>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <random>
#include <sstream>

namespace siro {

std::string json_escape(const std::string& in) {
    std::string out;
    out.reserve(in.size() + 8);
    for (unsigned char c : in) {
        switch (c) {
            case '"':
                out += "\\\"";
                break;
            case '\\':
                out += "\\\\";
                break;
            case '\b':
                out += "\\b";
                break;
            case '\f':
                out += "\\f";
                break;
            case '\n':
                out += "\\n";
                break;
            case '\r':
                out += "\\r";
                break;
            case '\t':
                out += "\\t";
                break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                    out += buf;
                } else {
                    out += static_cast<char>(c);
                }
        }
    }
    return out;
}

static std::size_t skip_ws(const std::string& s, std::size_t i) {
    while (i < s.size() && std::isspace(static_cast<unsigned char>(s[i]))) {
        ++i;
    }
    return i;
}

static bool parse_string(const std::string& s, std::size_t* i, std::string* out) {
    if (*i >= s.size() || s[*i] != '"') {
        return false;
    }
    ++*i;
    std::string value;
    while (*i < s.size()) {
        char c = s[*i];
        ++*i;
        if (c == '"') {
            *out = value;
            return true;
        }
        if (c == '\\' && *i < s.size()) {
            char e = s[*i];
            ++*i;
            switch (e) {
                case '"':
                case '\\':
                case '/':
                    value += e;
                    break;
                case 'b':
                    value += '\b';
                    break;
                case 'f':
                    value += '\f';
                    break;
                case 'n':
                    value += '\n';
                    break;
                case 'r':
                    value += '\r';
                    break;
                case 't':
                    value += '\t';
                    break;
                case 'u':
                    if (*i + 4 <= s.size()) {
                        *i += 4;
                    }
                    value += '?';
                    break;
                default:
                    value += e;
            }
        } else {
            value += c;
        }
    }
    return false;
}

static bool skip_value(const std::string& s, std::size_t* i);

static bool skip_object_or_array(const std::string& s, std::size_t* i, char open, char close) {
    if (*i >= s.size() || s[*i] != open) {
        return false;
    }
    ++*i;
    *i = skip_ws(s, *i);
    if (*i < s.size() && s[*i] == close) {
        ++*i;
        return true;
    }
    while (*i < s.size()) {
        if (open == '{') {
            std::string key;
            if (!parse_string(s, i, &key)) {
                return false;
            }
            *i = skip_ws(s, *i);
            if (*i >= s.size() || s[*i] != ':') {
                return false;
            }
            ++*i;
        }
        if (!skip_value(s, i)) {
            return false;
        }
        *i = skip_ws(s, *i);
        if (*i < s.size() && s[*i] == ',') {
            ++*i;
            *i = skip_ws(s, *i);
            continue;
        }
        if (*i < s.size() && s[*i] == close) {
            ++*i;
            return true;
        }
        return false;
    }
    return false;
}

static bool skip_value(const std::string& s, std::size_t* i) {
    *i = skip_ws(s, *i);
    if (*i >= s.size()) {
        return false;
    }
    char c = s[*i];
    if (c == '"') {
        std::string tmp;
        return parse_string(s, i, &tmp);
    }
    if (c == '{') {
        return skip_object_or_array(s, i, '{', '}');
    }
    if (c == '[') {
        return skip_object_or_array(s, i, '[', ']');
    }
    if (s.compare(*i, 4, "true") == 0) {
        *i += 4;
        return true;
    }
    if (s.compare(*i, 5, "false") == 0) {
        *i += 5;
        return true;
    }
    if (s.compare(*i, 4, "null") == 0) {
        *i += 4;
        return true;
    }
    if (c == '-' || std::isdigit(static_cast<unsigned char>(c))) {
        ++*i;
        while (*i < s.size() &&
               (std::isdigit(static_cast<unsigned char>(s[*i])) || s[*i] == '.' || s[*i] == 'e' ||
                s[*i] == 'E' || s[*i] == '+' || s[*i] == '-')) {
            ++*i;
        }
        return true;
    }
    return false;
}

static bool find_key(const std::string& json, const std::string& key, std::size_t* value_at) {
    std::size_t i = skip_ws(json, 0);
    if (i >= json.size() || json[i] != '{') {
        return false;
    }
    ++i;
    i = skip_ws(json, i);
    while (i < json.size() && json[i] != '}') {
        std::string found;
        if (!parse_string(json, &i, &found)) {
            return false;
        }
        i = skip_ws(json, i);
        if (i >= json.size() || json[i] != ':') {
            return false;
        }
        ++i;
        i = skip_ws(json, i);
        if (found == key) {
            *value_at = i;
            return true;
        }
        if (!skip_value(json, &i)) {
            return false;
        }
        i = skip_ws(json, i);
        if (i < json.size() && json[i] == ',') {
            ++i;
            i = skip_ws(json, i);
        }
    }
    return false;
}

bool json_extract_string(const std::string& json, const std::string& key, std::string* out) {
    std::size_t i = 0;
    if (!find_key(json, key, &i)) {
        return false;
    }
    i = skip_ws(json, i);
    if (i < json.size() && json.compare(i, 4, "null") == 0) {
        out->clear();
        return true;
    }
    return parse_string(json, &i, out);
}

bool json_extract_raw(const std::string& json, const std::string& key, std::string* out) {
    std::size_t i = 0;
    if (!find_key(json, key, &i)) {
        return false;
    }
    i = skip_ws(json, i);
    std::size_t start = i;
    if (!skip_value(json, &i)) {
        return false;
    }
    *out = json.substr(start, i - start);
    return true;
}

std::string utc_now_iso() {
    timespec ts{};
    clock_gettime(CLOCK_REALTIME, &ts);
    std::tm tm{};
    gmtime_r(&ts.tv_sec, &tm);
    char buf[64];
    std::snprintf(
        buf,
        sizeof(buf),
        "%04d-%02d-%02dT%02d:%02d:%02d.%03ldZ",
        tm.tm_year + 1900,
        tm.tm_mon + 1,
        tm.tm_mday,
        tm.tm_hour,
        tm.tm_min,
        tm.tm_sec,
        ts.tv_nsec / 1000000
    );
    return buf;
}

std::uint64_t mono_ns() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<std::uint64_t>(ts.tv_sec) * 1000000000ull +
           static_cast<std::uint64_t>(ts.tv_nsec);
}

std::string new_id() {
    static thread_local std::mt19937_64 rng{std::random_device{}()};
    std::uniform_int_distribution<std::uint64_t> dist;
    std::uint64_t a = dist(rng);
    std::uint64_t b = dist(rng);
    char buf[37];
    std::snprintf(
        buf,
        sizeof(buf),
        "%08x-%04x-%04x-%04x-%012llx",
        static_cast<unsigned>(a >> 32),
        static_cast<unsigned>((a >> 16) & 0xffffu),
        static_cast<unsigned>(a & 0xffffu),
        static_cast<unsigned>((b >> 48) & 0xffffu),
        static_cast<unsigned long long>(b & 0xffffffffffffull)
    );
    return buf;
}

}  // namespace siro
