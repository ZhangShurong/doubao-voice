/*
 * doubao-voice —— fcitx5 语音输入插件。
 *
 * 不是"另一个输入法"，而是常驻模块：在 PreInputMethod 阶段旁听按键，
 * 因此不用切输入法，囧月拼音照常工作。按住触发键说话，松开上屏。
 */

#include <fcitx/addonfactory.h>
#include <fcitx/addoninstance.h>
#include <fcitx/addonmanager.h>
#include <fcitx/event.h>
#include <fcitx/inputcontext.h>
#include <fcitx/inputpanel.h>
#include <fcitx/instance.h>

#include <fcitx-utils/event.h>
#include <fcitx-utils/eventloopinterface.h>
#include <fcitx-utils/keysym.h>

#include <fcntl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#include <cerrno>
#include <cstdint>
#include <ctime>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <set>
#include <string>

#ifndef VOXD_PATH
#define VOXD_PATH "voxd.py"
#endif

namespace {

constexpr const char *kSocketName = "doubao-voice.sock";

std::string configDir() {
    const char *home = std::getenv("HOME");
    return std::string(home ? home : "/tmp") + "/.config/doubao-voice";
}

std::string runtimeDir() {
    const char *runtime = std::getenv("XDG_RUNTIME_DIR");
    return runtime && *runtime ? std::string(runtime) : std::string("/tmp");
}

std::string socketPath() { return runtimeDir() + "/" + kSocketName; }

std::string runtimeLogPath() { return runtimeDir() + "/doubao-voice.log"; }

// 触发键：~/.config/doubao-voice/key
fcitx::KeySym triggerSym() {
    static const struct {
        const char *name;
        fcitx::KeySym sym;
    } table[] = {
        {"Super_R", FcitxKey_Super_R},     {"Super_L", FcitxKey_Super_L},
        {"Control_R", FcitxKey_Control_R}, {"Control_L", FcitxKey_Control_L},
        {"Alt_R", FcitxKey_Alt_R},         {"Menu", FcitxKey_Menu},
        {"F9", FcitxKey_F9},               {"F8", FcitxKey_F8},
    };
    std::ifstream in(configDir() + "/key");
    std::string name;
    if (in >> name) {
        for (const auto &item : table) {
            if (name == item.name) {
                return item.sym;
            }
        }
    }
    return FcitxKey_Super_R;
}

size_t utf8Length(const std::string &text) {
    size_t count = 0;
    for (unsigned char ch : text) {
        if ((ch & 0xC0) != 0x80) {
            ++count;
        }
    }
    return count;
}

bool debugEnabled() {
    struct stat st {};
    return ::stat((configDir() + "/debug").c_str(), &st) == 0;
}

void debugLog(const std::string &line) {
    if (!debugEnabled()) {
        return;
    }
    if (FILE *fp = std::fopen((runtimeLogPath() + ".keys").c_str(), "a")) {
        std::fprintf(fp, "%s\n", line.c_str());
        std::fclose(fp);
    }
}

class VoiceAddon final : public fcitx::AddonInstance {
public:
    explicit VoiceAddon(fcitx::Instance *instance) : instance_(instance) {
        handler_ = instance_->watchEvent(
            fcitx::EventType::InputContextKeyEvent,
            fcitx::EventWatcherPhase::PreInputMethod,
            [this](fcitx::Event &event) { handleKey(event); });
    }

    ~VoiceAddon() override {
        detachSocket();
        ic_ = nullptr;
    }

private:
    void handleKey(fcitx::Event &event) {
        auto &keyEvent = static_cast<fcitx::KeyEvent &>(event);
        const auto sym = keyEvent.key().sym();
        const bool release = keyEvent.isRelease();

        // 等润色结果的窗口里用户只要敲了键，就放弃替换，免得删掉他新打的字
        if (waitingReplace_) {
            waitingReplace_ = false;
            userTyped_ = true;
            finishSession();
            return;
        }

        if (debugEnabled()) {
            debugLog("key sym=" + std::to_string(static_cast<unsigned>(sym)) +
                     " release=" + (release ? "1" : "0") +
                     " listening=" + (listening_ ? "1" : "0"));
        }

        if (!release) {
            if (sym == triggerSym() && !listening_) {
                startListening(keyEvent.inputContext());
                keyEvent.filter();
            }
            return;
        }

        // 松手即收尾。不比对 sym：部分前端在 release 上给的 sym 并不稳定。
        if (listening_) {
            stopListening();
            keyEvent.filter();
        }
    }

    void startListening(fcitx::InputContext *ic) {
        if (ic == nullptr) {
            return;
        }
        if (closeTimer_) {
            closeTimer_.reset();
            finishSession();
        }
        verifyTimer_.reset();
        ic_ = ic;
        listening_ = true;
        partial_.clear();
        debugLog("start program=" + ic->program());

        if (!connectDaemon()) {
            debugLog("start failed: no daemon");
            listening_ = false;
            ic_ = nullptr;
            clearPreedit();
            return;
        }
        sendLine("START");
        attachSocket();
    }

    void stopListening() {
        listening_ = false;
        debugLog("stop");
        if (fd_ >= 0) {
            sendLine("STOP");
        }
    }

    void finishSession() {
        closeTimer_.reset();
        verifyTimer_.reset();
        deletePending_ = false;
        pendingText_.clear();
        lastCommitted_.clear();
        detachSocket();
        if (ic_) {
            clearPreedit();
        }
        ic_ = nullptr;
        partial_.clear();
        lastLen_ = 0;
        waitingReplace_ = false;
        userTyped_ = false;
        listening_ = false;
    }

    // 提交后留一小段窗口，等润色结果回来做替换
    void scheduleClose(int milliseconds) {
        closeTimer_.reset();
        closeTimer_ = instance_->eventLoop().addTimeEvent(
            CLOCK_MONOTONIC,
            fcitx::now(CLOCK_MONOTONIC) + static_cast<uint64_t>(milliseconds) * 1000ULL,
            0,
            [this](fcitx::EventSourceTime *, uint64_t) {
                finishSession();
                return false;
            });
    }

    bool canReplace() const {
        // 只替换"刚才这一句"，长度异常就放弃，避免误删上下文
        return ic_ != nullptr && ic_->hasFocus() && lastLen_ > 0 && lastLen_ <= 200 &&
               ic_->capabilityFlags().test(fcitx::CapabilityFlag::SurroundingText) &&
               blacklist_.count(ic_->program()) == 0;
    }

    // ---- 守护进程 ----
    bool tryConnect() {
        const std::string path = socketPath();
        int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
        if (fd < 0) {
            return false;
        }
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        std::strncpy(addr.sun_path, path.c_str(), sizeof(addr.sun_path) - 1);
        if (::connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) < 0) {
            ::close(fd);
            return false;
        }
        fd_ = fd;
        inbuf_.clear();
        return true;
    }

    bool connectDaemon() {
        if (fd_ >= 0) {
            return true;
        }
        if (tryConnect()) {
            return true;
        }
        // 连不上：可能是上一次留下的死 socket，删掉再拉起守护进程。
        ::unlink(socketPath().c_str());
        if (!spawnDaemon()) {
            return false;
        }
        for (int i = 0; i < 50; ++i) {
            ::usleep(100 * 1000);
            if (tryConnect()) {
                return true;
            }
        }
        return false;
    }

    bool spawnDaemon() {
        pid_t pid = ::fork();
        if (pid < 0) {
            return false;
        }
        if (pid == 0) {
            ::setsid();
            int logFd = ::open(runtimeLogPath().c_str(),
                               O_WRONLY | O_CREAT | O_APPEND, 0600);
            if (logFd >= 0) {
                ::dup2(logFd, STDOUT_FILENO);
                ::dup2(logFd, STDERR_FILENO);
                if (logFd > STDERR_FILENO) {
                    ::close(logFd);
                }
            }
            ::execlp("python3", "python3", VOXD_PATH, nullptr);
            ::_exit(127);
        }
        return true;
    }

    void attachSocket() {
        if (fd_ < 0 || io_) {
            return;
        }
        io_ = instance_->eventLoop().addIOEvent(
            fd_, fcitx::IOEventFlag::In,
            [this](fcitx::EventSourceIO *, int, fcitx::IOEventFlags) {
                return onReadable();
            });
    }

    void detachSocket() {
        io_.reset();
        if (fd_ >= 0) {
            ::close(fd_);
            fd_ = -1;
        }
        inbuf_.clear();
    }

    bool onReadable() {
        char buf[4096];
        for (;;) {
            ssize_t n = ::read(fd_, buf, sizeof(buf));
            if (n > 0) {
                inbuf_.append(buf, static_cast<size_t>(n));
                continue;
            }
            if (n == 0) {
                onDaemonClosed();
                return false;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                break;
            }
            onDaemonClosed();
            return false;
        }
        handleLines();
        return true;
    }

    void handleLines() {
        size_t pos;
        while ((pos = inbuf_.find('\n')) != std::string::npos) {
            std::string line = inbuf_.substr(0, pos);
            inbuf_.erase(0, pos + 1);
            if (line.empty()) {
                continue;
            }
            const char tag = line[0];
            const std::string body =
                line.size() > 2 ? line.substr(2) : std::string();
            switch (tag) {
            case 'S':
                // 不在输入框里写任何提示文字，状态交给悬浮指示器。
                break;
            case 'P':
                if (!body.empty()) {
                    partial_ = body;
                    setPreedit(body);
                }
                break;
            case 'F':
                debugLog("final: " + body);
                if (ic_ && !body.empty()) {
                    ic_->commitString(body);
                    partial_.clear();
                    lastLen_ = utf8Length(body);
                    lastCommitted_ = body;
                    waitingReplace_ = true;
                    userTyped_ = false;
                    scheduleClose(5000);
                } else {
                    finishSession();
                }
                break;
            case 'R':
                debugLog("replace: " + body);
                handleReplace(body);
                break;
            case 'E':
                debugLog("error line: " + line);
                finishSession();
                break;
            default:
                // 未知消息直接忽略，绝不能因为一条 UI 消息把会话打断。
                break;
            }
            if (fd_ < 0) {
                break;
            }
        }
    }

    void onDaemonClosed() {
        if (listening_ && ic_ && !partial_.empty()) {
            ic_->commitString(partial_);
        }
        finishSession();
    }

    bool sendLine(const std::string &line) {
        if (fd_ < 0) {
            return false;
        }
        const std::string data = line + "\n";
        size_t off = 0;
        while (off < data.size()) {
            ssize_t n = ::write(fd_, data.data() + off, data.size() - off);
            if (n <= 0) {
                return false;
            }
            off += static_cast<size_t>(n);
        }
        return true;
    }

    // 润色结果迟到：先删掉刚提交的那段，确认真的删掉了再写新的。
    // 有些客户端（Electron 系）会声称支持 surrounding text 却删不掉，
    // 那种情况一律保留原文，绝不重复上屏。
    void handleReplace(const std::string &body) {
        if (body.empty() || !canReplace() || userTyped_) {
            finishSession();
            return;
        }
        const auto &before = ic_->surroundingText();
        if (!before.isValid() ||
            before.text().find(lastCommitted_) == std::string::npos) {
            debugLog("replace skipped: no reliable surrounding text (program=" +
                     ic_->program() + ")");
            blacklist_.insert(ic_->program());
            finishSession();
            return;
        }
        pendingText_ = body;
        deletePending_ = true;
        ic_->deleteSurroundingText(-static_cast<int>(lastLen_), lastLen_);
        verifyTimer_.reset();
        verifyTimer_ = instance_->eventLoop().addTimeEvent(
            CLOCK_MONOTONIC,
            fcitx::now(CLOCK_MONOTONIC) + 150 * 1000ULL, 0,
            [this](fcitx::EventSourceTime *, uint64_t) {
                verifyDeletion();
                return false;
            });
    }

    void verifyDeletion() {
        verifyTimer_.reset();
        if (!deletePending_) {
            return;
        }
        deletePending_ = false;
        if (ic_ == nullptr || !ic_->hasFocus()) {
            finishSession();
            return;
        }
        const auto &after = ic_->surroundingText();
        if (after.isValid() &&
            after.text().find(lastCommitted_) != std::string::npos) {
            debugLog("replace aborted: client kept the old text (program=" +
                     ic_->program() + ")");
            blacklist_.insert(ic_->program());
            finishSession();
            return;
        }
        ic_->commitString(pendingText_);
        lastCommitted_ = pendingText_;
        lastLen_ = utf8Length(pendingText_);
        pendingText_.clear();
        waitingReplace_ = false;
        scheduleClose(600);
    }

    void setPreedit(const std::string &text) {
        if (ic_ == nullptr || !ic_->hasFocus()) {
            return;
        }
        fcitx::Text preedit;
        preedit.append(text);
        ic_->inputPanel().setClientPreedit(preedit);
        ic_->updatePreedit();
    }

    void clearPreedit() {
        if (ic_ == nullptr) {
            return;
        }
        ic_->inputPanel().reset();
        ic_->updatePreedit();
    }

    fcitx::Instance *instance_;
    std::unique_ptr<fcitx::HandlerTableEntry<fcitx::EventHandler>> handler_;
    std::unique_ptr<fcitx::EventSourceIO> io_;
    int fd_ = -1;
    std::string inbuf_;
    std::string partial_;
    fcitx::InputContext *ic_ = nullptr;
    bool listening_ = false;
    size_t lastLen_ = 0;
    bool waitingReplace_ = false;
    bool userTyped_ = false;
    std::string lastCommitted_;
    std::string pendingText_;
    bool deletePending_ = false;
    std::unique_ptr<fcitx::EventSourceTime> verifyTimer_;
    std::set<std::string> blacklist_;
    std::unique_ptr<fcitx::EventSourceTime> closeTimer_;
};

class VoiceAddonFactory final : public fcitx::AddonFactory {
public:
    fcitx::AddonInstance *create(fcitx::AddonManager *manager) override {
        return new VoiceAddon(manager->instance());
    }
};

} // namespace

FCITX_ADDON_FACTORY(VoiceAddonFactory);
