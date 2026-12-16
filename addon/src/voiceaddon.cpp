/*
 * doubao-voice —— fcitx5 语音输入插件。
 *
 * 设计要点：
 *   * 不是另一个输入法，而是常驻模块，在 PreInputMethod 阶段旁听按键，
 *     所以不用切输入法，囧月拼音照常工作。
 *   * 不持有裸 InputContext 指针，改用 TrackableObjectReference，
 *     客户端窗口关掉后引用自动失效，避免悬空指针把 fcitx5 带崩。
 *   * 窗口失焦立即中止本次会话，绝不往已经消失的输入框里写东西。
 */

#include <fcitx/addonfactory.h>
#include <fcitx/addoninstance.h>
#include <fcitx/addonmanager.h>
#include <fcitx/event.h>
#include <fcitx/inputcontext.h>
#include <fcitx/inputpanel.h>
#include <fcitx/instance.h>
#include <fcitx/text.h>

#include <fcitx-utils/event.h>
#include <fcitx-utils/eventloopinterface.h>
#include <fcitx-utils/keysym.h>
#include <fcitx-utils/trackableobject.h>
#include <fcitx-utils/capabilityflags.h>

#include <fcntl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <unistd.h>

#include <cerrno>
#include <cctype>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <fstream>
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
        keyHandler_ = instance_->watchEvent(
            fcitx::EventType::InputContextKeyEvent,
            fcitx::EventWatcherPhase::PreInputMethod,
            [this](fcitx::Event &event) { handleKey(event); });
        commitHandler_ = instance_->watchEvent(
            fcitx::EventType::InputContextCommitString,
            fcitx::EventWatcherPhase::PostInputMethod,
            [this](fcitx::Event &event) { handleCommit(event); });
        commitWithCursorHandler_ = instance_->watchEvent(
            fcitx::EventType::InputContextCommitStringWithCursor,
            fcitx::EventWatcherPhase::PostInputMethod,
            [this](fcitx::Event &event) { handleCommitWithCursor(event); });
    }

    ~VoiceAddon() override { detachSocket(); }

private:
    fcitx::InputContext *ic() const { return icRef_.get(); }

    // ---- 按键 ----
    void handleKey(fcitx::Event &event) {
        auto &keyEvent = static_cast<fcitx::KeyEvent &>(event);
        const auto sym = keyEvent.key().sym();
        const bool release = keyEvent.isRelease();

        if (debugEnabled()) {
            debugLog("key sym=" + std::to_string(static_cast<unsigned>(sym)) +
                     " release=" + (release ? "1" : "0") +
                     " listening=" + (listening_ ? "1" : "0"));
        }

        if (!release) {
            if (sym == triggerSym() && !listening_) {
                // 上一句还在等润色结果（预编辑还挂着），先别开新会话：
                // daemon 这时只会回 E busy，容易把两段文本搅在一起。
                if (settling_) {
                    return;
                }
                startListening(keyEvent.inputContext());
                keyEvent.filter();
                return;
            }
            // 定稿前用户已经开始敲字：撤掉预编辑，别和输入法的组合文本打架
            if (settling_ && !suppressed_) {
                clearPreedit();
                suppressed_ = true;
            }
            return;
        }

        if (listening_) {
            stopListening();
            keyEvent.filter();
        }
    }

    void startListening(fcitx::InputContext *context) {
        if (context == nullptr) {
            return;
        }
        icRef_ = context->watch();
        listening_ = true;
        settling_ = false;
        suppressed_ = false;
        aborted_ = false;
        partial_.clear();
        pendingPreedit_.clear();
        preeditDirty_ = false;
        debugLog("start program=" + context->program());

        if (!connectDaemon()) {
            debugLog("start failed: no daemon");
            listening_ = false;
            icRef_.unwatch();
            return;
        }
        // 先把插件旁听到的最近手动输入词/短语作为上下文发给 daemon
        for (const auto &item : typedRecent_) {
            sendLine("CTX " + item);
        }
        sendLine("START");
        attachSocket();
    }

    void stopListening() {
        listening_ = false;
        // 松手后先留着预编辑：ASR 定稿 + 润色还要 1~2 秒，这段空白期
        // 让用户先看到刚说的话。F 到达时再 clearPreedit + 一次性提交，
        // 预编辑是 DontCommit，客户端点击/失焦不会把它当正文写进去。
        settling_ = true;
        suppressed_ = false;
        debugLog("stop");
        if (fd_ >= 0) {
            sendLine("STOP");
        }
    }

    void finishSession() {
        detachSocket();
        if (ic() != nullptr) {
            clearPreedit();
        }
        icRef_.unwatch();
        partial_.clear();
        pendingPreedit_.clear();
        preeditDirty_ = false;
        listening_ = false;
        settling_ = false;
        suppressed_ = false;
        aborted_ = false;
    }

    // ---- 守护进程 ----
    bool tryConnect() {
        int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
        if (fd < 0) {
            return false;
        }
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        const std::string path = socketPath();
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
        return fd_ >= 0;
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
            case 'P':
                // 边说边出字；松手后 ASR 定稿前也继续刷新预编辑。
                // 用户一旦开始敲字（suppressed_）就不再画，避免抢输入法状态。
                if (!aborted_ && !suppressed_ && (listening_ || settling_) && !body.empty()) {
                    if (body != partial_) {
                        partial_ = body;
                        pendingPreedit_ = body;
                        preeditDirty_ = true;
                    }
                }
                break;
            case 'T':
                // 流式润色预览：只更新光标处的显示，不改 partial_。
                // daemon 中途挂掉时仍回退提交完整的 ASR 原文，而不是半截润色。
                if (!aborted_ && !suppressed_ && settling_ && !body.empty()) {
                    pendingPreedit_ = body;
                    preeditDirty_ = true;
                }
                break;
            case 'F':
                debugLog("final: " + body);
                if (!aborted_ && !body.empty()) {
                    clearPreedit();
                    if (auto *context = ic(); context && context->hasFocus()) {
                        skipNextVoiceCommit_ = true;
                        context->commitString(body);
                    }
                }
                finishSession();
                break;
            case 'E':
                debugLog("error line: " + line);
                finishSession();
                break;
            default:
                // 未知消息直接忽略，绝不能因为一条 UI 消息把会话打断
                break;
            }
            if (fd_ < 0) {
                break;
            }
        }
        // 同一次读取里可能叠着多条 P：只把最新的文本推给客户端一次，
        // 避免排队多个 updatePreedit 事件把同一段预编辑重复刷好几遍。
        if (preeditDirty_) {
            preeditDirty_ = false;
            if (!aborted_ && !suppressed_ && (listening_ || settling_) &&
                !pendingPreedit_.empty()) {
                setPreedit(pendingPreedit_);
            }
        }
    }

    void onDaemonClosed() {
        // 会话中途 daemon 挂了：把已经看到的中间结果提交掉，别丢字。
        if (!aborted_ && !partial_.empty()) {
            if (auto *context = ic(); context && context->hasFocus()) {
                clearPreedit();
                skipNextVoiceCommit_ = true;
                context->commitString(partial_);
            }
        }
        finishSession();
    }

    // ---- 手动输入旁听（用于给下一次听写提供上下文）----
    void handleCommit(fcitx::Event &event) {
        auto &commit = static_cast<fcitx::CommitStringEvent &>(event);
        if (skipNextVoiceCommit_) {
            skipNextVoiceCommit_ = false;
            return;
        }
        if (isSensitiveContext(commit.inputContext())) {
            return;
        }
        rememberTyped(commit.text());
    }

    void handleCommitWithCursor(fcitx::Event &event) {
        auto &commit = static_cast<fcitx::CommitStringWithCursorEvent &>(event);
        if (skipNextVoiceCommit_) {
            skipNextVoiceCommit_ = false;
            return;
        }
        if (isSensitiveContext(commit.inputContext())) {
            return;
        }
        rememberTyped(commit.text());
    }

    static bool isSensitiveContext(fcitx::InputContext *context) {
        if (context == nullptr) {
            return false;
        }
        const auto flags = context->capabilityFlags();
        return flags.test(fcitx::CapabilityFlag::Password) ||
               flags.test(fcitx::CapabilityFlag::Sensitive);
    }

    void rememberTyped(const std::string &text) {
        std::string cleaned;
        cleaned.reserve(text.size());
        for (char ch : text) {
            if (ch == '\r' || ch == '\n' || ch == '\t') {
                cleaned.push_back(' ');
            } else {
                cleaned.push_back(ch);
            }
        }
        size_t begin = 0;
        size_t end = cleaned.size();
        while (begin < end &&
               std::isspace(static_cast<unsigned char>(cleaned[begin]))) {
            ++begin;
        }
        while (end > begin &&
               std::isspace(static_cast<unsigned char>(cleaned[end - 1]))) {
            --end;
        }
        cleaned = cleaned.substr(begin, end - begin);
        if (cleaned.empty() || cleaned.size() > 120) {
            return;
        }
        bool meaningful = false;
        for (unsigned char ch : cleaned) {
            if (ch >= 0x80 || std::isalnum(ch)) {
                meaningful = true;
                break;
            }
        }
        if (!meaningful) {
            return;
        }
        for (auto it = typedRecent_.begin(); it != typedRecent_.end(); ++it) {
            if (*it == cleaned) {
                typedRecent_.erase(it);
                break;
            }
        }
        typedRecent_.push_back(cleaned);
        while (typedRecent_.size() > 12) {
            typedRecent_.pop_front();
        }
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

    void setPreedit(const std::string &text) {
        auto *context = ic();
        if (context == nullptr || !context->hasFocus()) {
            return;
        }
        fcitx::Text preedit;
        // 标成 DontCommit：客户端在点击/失焦/reset 时会把“可提交的预编辑”
        // 当成正文提交（fcitx5-gtk 的 commit_preedit、fcitx5-qt 的
        // commitPreedit），而我们的最终文本只在 F 里提交一次。不标记的话，
        // 听写中点一下鼠标就会把预编辑写进输入框，F 再写一次，接缝处错位重复。
        preedit.append(text, fcitx::TextFormatFlag::DontCommit);
        context->inputPanel().setClientPreedit(preedit);
        context->updatePreedit();
    }

    void clearPreedit() {
        auto *context = ic();
        if (context == nullptr) {
            return;
        }
        context->inputPanel().reset();
        context->updatePreedit();
    }

    fcitx::Instance *instance_;
    std::unique_ptr<fcitx::HandlerTableEntry<fcitx::EventHandler>> keyHandler_;
    std::unique_ptr<fcitx::HandlerTableEntry<fcitx::EventHandler>> commitHandler_;
    std::unique_ptr<fcitx::HandlerTableEntry<fcitx::EventHandler>>
        commitWithCursorHandler_;
    std::unique_ptr<fcitx::EventSourceIO> io_;
    fcitx::TrackableObjectReference<fcitx::InputContext> icRef_;
    int fd_ = -1;
    std::string inbuf_;
    std::string partial_;
    std::string pendingPreedit_;
    bool listening_ = false;   // 按住触发键、麦克风收音中
    bool settling_ = false;    // 已松手，等 daemon 的 F/E（预编辑先挂着）
    bool suppressed_ = false;  // 用户开始敲字，预编辑已撤掉
    bool aborted_ = false;
    bool preeditDirty_ = false;  // 有新的 P 等待刷新
    std::deque<std::string> typedRecent_;  // 最近手动输入提交的词/短语
    bool skipNextVoiceCommit_ = false;     // 下一次 commit 是插件自己发的
};

class VoiceAddonFactory final : public fcitx::AddonFactory {
public:
    fcitx::AddonInstance *create(fcitx::AddonManager *manager) override {
        return new VoiceAddon(manager->instance());
    }
};

} // namespace

FCITX_ADDON_FACTORY(VoiceAddonFactory);
