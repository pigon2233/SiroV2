#include "eventd.hpp"

#include <fcntl.h>
#include <jpeglib.h>
#include <linux/videodev2.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <setjmp.h>

namespace siro {

struct Buffer {
    void* start = nullptr;
    std::size_t length = 0;
};

Camera::Camera(Config cfg) : cfg_(std::move(cfg)) {}

Camera::~Camera() { close(); }

void Camera::close() {
    if (fd_ >= 0) {
        v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        ioctl(fd_, VIDIOC_STREAMOFF, &type);
        if (buffers_ != nullptr) {
            auto* bufs = static_cast<Buffer*>(buffers_);
            for (unsigned i = 0; i < buffer_count_; ++i) {
                if (bufs[i].start && bufs[i].start != MAP_FAILED) {
                    munmap(bufs[i].start, bufs[i].length);
                }
            }
            delete[] bufs;
            buffers_ = nullptr;
            buffer_count_ = 0;
        }
        ::close(fd_);
        fd_ = -1;
    }
}

static int xioctl(int fd, unsigned long req, void* arg) {
    int r;
    do {
        r = ioctl(fd, req, arg);
    } while (r == -1 && errno == EINTR);
    return r;
}

bool Camera::open_v4l2() {
    close();
    std::string device = cfg_.camera_device;
    if (device.empty() || device == "auto") {
        device = "/dev/video0";
    }
    fd_ = ::open(device.c_str(), O_RDWR | O_NONBLOCK);
    if (fd_ < 0) {
        detail_ = "open failed";
        return false;
    }
    v4l2_capability cap {};
    if (xioctl(fd_, VIDIOC_QUERYCAP, &cap) < 0 || !(cap.capabilities & V4L2_CAP_VIDEO_CAPTURE)) {
        detail_ = "not a capture device";
        close();
        return false;
    }
    v4l2_format fmt {};
    fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    fmt.fmt.pix.width = 640;
    fmt.fmt.pix.height = 480;
    fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_MJPEG;
    fmt.fmt.pix.field = V4L2_FIELD_NONE;
    if (xioctl(fd_, VIDIOC_S_FMT, &fmt) < 0 || fmt.fmt.pix.pixelformat != V4L2_PIX_FMT_MJPEG) {
        fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_YUYV;
        if (xioctl(fd_, VIDIOC_S_FMT, &fmt) < 0) {
            detail_ = "format failed";
            close();
            return false;
        }
    }
    pixfmt_ = fmt.fmt.pix.pixelformat;
    width_ = static_cast<int>(fmt.fmt.pix.width);
    height_ = static_cast<int>(fmt.fmt.pix.height);

    v4l2_requestbuffers req {};
    req.count = 2;
    req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    req.memory = V4L2_MEMORY_MMAP;
    if (xioctl(fd_, VIDIOC_REQBUFS, &req) < 0 || req.count < 1) {
        detail_ = "reqbufs failed";
        close();
        return false;
    }
    auto* bufs = new Buffer[req.count];
    buffers_ = bufs;
    buffer_count_ = req.count;
    for (unsigned i = 0; i < req.count; ++i) {
        v4l2_buffer buf {};
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        buf.memory = V4L2_MEMORY_MMAP;
        buf.index = i;
        if (xioctl(fd_, VIDIOC_QUERYBUF, &buf) < 0) {
            detail_ = "querybuf failed";
            close();
            return false;
        }
        bufs[i].length = buf.length;
        bufs[i].start = mmap(nullptr, buf.length, PROT_READ | PROT_WRITE, MAP_SHARED, fd_, buf.m.offset);
        if (bufs[i].start == MAP_FAILED) {
            detail_ = "mmap failed";
            close();
            return false;
        }
        if (xioctl(fd_, VIDIOC_QBUF, &buf) < 0) {
            detail_ = "qbuf failed";
            close();
            return false;
        }
    }
    v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    if (xioctl(fd_, VIDIOC_STREAMON, &type) < 0) {
        detail_ = "streamon failed";
        close();
        return false;
    }
    detail_ = "ok";
    return true;
}

static Frame yuyv_to_rgb(const std::uint8_t* src, int width, int height) {
    Frame frame;
    frame.width = width;
    frame.height = height;
    frame.rgb.resize(static_cast<std::size_t>(width * height * 3));
    for (int i = 0; i < width * height / 2; ++i) {
        int y0 = src[i * 4 + 0];
        int u = src[i * 4 + 1] - 128;
        int y1 = src[i * 4 + 2];
        int v = src[i * 4 + 3] - 128;
        auto put = [&](int y, int px) {
            int r = y + ((359 * v) >> 8);
            int g = y - ((88 * u + 183 * v) >> 8);
            int b = y + ((454 * u) >> 8);
            frame.rgb[static_cast<std::size_t>(px * 3 + 0)] =
                static_cast<std::uint8_t>(std::clamp(r, 0, 255));
            frame.rgb[static_cast<std::size_t>(px * 3 + 1)] =
                static_cast<std::uint8_t>(std::clamp(g, 0, 255));
            frame.rgb[static_cast<std::size_t>(px * 3 + 2)] =
                static_cast<std::uint8_t>(std::clamp(b, 0, 255));
        };
        put(y0, i * 2);
        put(y1, i * 2 + 1);
    }
    return frame;
}

bool Camera::capture_v4l2(Frame* out, std::vector<std::uint8_t>* jpeg_passthrough) {
    if (fd_ < 0 && !open_v4l2()) {
        return false;
    }
    fd_set fds;
    FD_ZERO(&fds);
    FD_SET(fd_, &fds);
    timeval tv {1, 0};
    int r = select(fd_ + 1, &fds, nullptr, nullptr, &tv);
    if (r <= 0) {
        detail_ = "timeout";
        close();
        return false;
    }
    // Drain the mmap queue and keep only the newest frame so 1 fps logging
    // does not train on a stale buffer (V4L2 streaming capture pattern).
    v4l2_buffer latest {};
    bool got = false;
    while (true) {
        v4l2_buffer buf {};
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        buf.memory = V4L2_MEMORY_MMAP;
        if (xioctl(fd_, VIDIOC_DQBUF, &buf) < 0) {
            if (errno == EAGAIN) {
                break;
            }
            detail_ = "dqbuf failed";
            close();
            return false;
        }
        if (got) {
            xioctl(fd_, VIDIOC_QBUF, &latest);
        }
        latest = buf;
        got = true;
    }
    if (!got) {
        detail_ = "empty queue";
        return false;
    }
    auto* bufs = static_cast<Buffer*>(buffers_);
    const auto* data = static_cast<const std::uint8_t*>(bufs[latest.index].start);
    bool ok = false;
    if (pixfmt_ == V4L2_PIX_FMT_MJPEG) {
        if (jpeg_passthrough != nullptr && width_ <= cfg_.camera_max_width) {
            jpeg_passthrough->assign(data, data + latest.bytesused);
        }
        ok = decode_jpeg(data, latest.bytesused, out);
    } else if (pixfmt_ == V4L2_PIX_FMT_YUYV) {
        *out = yuyv_to_rgb(data, width_, height_);
        ok = !out->rgb.empty();
    }
    xioctl(fd_, VIDIOC_QBUF, &latest);
    if (!ok) {
        detail_ = "decode failed";
        close();
    }
    return ok;
}

bool Camera::capture(Frame* out) {
    return capture_jpeg(nullptr, out);
}

bool Camera::capture_jpeg(std::vector<std::uint8_t>* jpeg, Frame* decoded) {
    if (cfg_.camera_source == "off") {
        detail_ = "camera off";
        return false;
    }
    if (cfg_.camera_source == "synth") {
        ++synth_tick_;
        *decoded = synth_frame(320, 240, synth_tick_);
        detail_ = "synth";
        if (jpeg != nullptr) {
            jpeg->clear();
        }
        return true;
    }
    if (jpeg != nullptr) {
        jpeg->clear();
    }
    return capture_v4l2(decoded, jpeg);
}

Frame synth_frame(int width, int height, std::uint64_t tick) {
    Frame frame;
    frame.width = width;
    frame.height = height;
    frame.rgb.resize(static_cast<std::size_t>(width * height * 3));
    for (int y = 0; y < height; ++y) {
        for (int x = 0; x < width; ++x) {
            std::size_t i = static_cast<std::size_t>((y * width + x) * 3);
            frame.rgb[i] = static_cast<std::uint8_t>((x + tick) & 255);
            frame.rgb[i + 1] = static_cast<std::uint8_t>((y * 2) & 255);
            frame.rgb[i + 2] = static_cast<std::uint8_t>((tick * 3) & 255);
        }
    }
    return frame;
}

Frame downscale(const Frame& in, int max_width) {
    if (in.width <= max_width || max_width <= 0) {
        return in;
    }
    Frame out;
    out.width = max_width;
    out.height = std::max(1, in.height * max_width / in.width);
    out.rgb.resize(static_cast<std::size_t>(out.width * out.height * 3));
    for (int y = 0; y < out.height; ++y) {
        int sy = y * in.height / out.height;
        for (int x = 0; x < out.width; ++x) {
            int sx = x * in.width / out.width;
            std::size_t di = static_cast<std::size_t>((y * out.width + x) * 3);
            std::size_t si = static_cast<std::size_t>((sy * in.width + sx) * 3);
            out.rgb[di] = in.rgb[si];
            out.rgb[di + 1] = in.rgb[si + 1];
            out.rgb[di + 2] = in.rgb[si + 2];
        }
    }
    return out;
}

bool encode_jpeg(const Frame& frame, int quality, std::vector<std::uint8_t>* out) {
    if (frame.width <= 0 || frame.height <= 0 || frame.rgb.empty()) {
        return false;
    }
    jpeg_compress_struct cinfo {};
    jpeg_error_mgr jerr {};
    cinfo.err = jpeg_std_error(&jerr);
    jpeg_create_compress(&cinfo);
    unsigned char* buf = nullptr;
    unsigned long buf_size = 0;
    jpeg_mem_dest(&cinfo, &buf, &buf_size);
    cinfo.image_width = static_cast<JDIMENSION>(frame.width);
    cinfo.image_height = static_cast<JDIMENSION>(frame.height);
    cinfo.input_components = 3;
    cinfo.in_color_space = JCS_RGB;
    jpeg_set_defaults(&cinfo);
    jpeg_set_quality(&cinfo, quality, TRUE);
    jpeg_start_compress(&cinfo, TRUE);
    while (cinfo.next_scanline < cinfo.image_height) {
        JSAMPROW row = const_cast<JSAMPROW>(
            &frame.rgb[static_cast<std::size_t>(cinfo.next_scanline * frame.width * 3)]
        );
        jpeg_write_scanlines(&cinfo, &row, 1);
    }
    jpeg_finish_compress(&cinfo);
    out->assign(buf, buf + buf_size);
    free(buf);
    jpeg_destroy_compress(&cinfo);
    return !out->empty();
}

struct JpegError {
    jpeg_error_mgr pub;
    jmp_buf jump;
};

static void jpeg_fail(j_common_ptr cinfo) {
    auto* err = reinterpret_cast<JpegError*>(cinfo->err);
    longjmp(err->jump, 1);
}

bool decode_jpeg(const std::uint8_t* data, std::size_t n, Frame* out) {
    jpeg_decompress_struct cinfo {};
    JpegError jerr {};
    cinfo.err = jpeg_std_error(&jerr.pub);
    jerr.pub.error_exit = jpeg_fail;
    if (setjmp(jerr.jump)) {
        jpeg_destroy_decompress(&cinfo);
        return false;
    }
    jpeg_create_decompress(&cinfo);
    jpeg_mem_src(&cinfo, data, static_cast<unsigned long>(n));
    if (jpeg_read_header(&cinfo, TRUE) != JPEG_HEADER_OK) {
        jpeg_destroy_decompress(&cinfo);
        return false;
    }
    cinfo.out_color_space = JCS_RGB;
    jpeg_start_decompress(&cinfo);
    out->width = static_cast<int>(cinfo.output_width);
    out->height = static_cast<int>(cinfo.output_height);
    out->rgb.resize(static_cast<std::size_t>(out->width * out->height * 3));
    while (cinfo.output_scanline < cinfo.output_height) {
        JSAMPROW row = &out->rgb[static_cast<std::size_t>(cinfo.output_scanline * out->width * 3)];
        jpeg_read_scanlines(&cinfo, &row, 1);
    }
    jpeg_finish_decompress(&cinfo);
    jpeg_destroy_decompress(&cinfo);
    return true;
}

}  // namespace siro
