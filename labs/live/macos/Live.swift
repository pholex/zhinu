// 羽瞳的原生部分「Xiaoyu Live.app」：按住快捷键说话、把话转成文字、在屏幕上显示一张卡片。
//
// 它不做任何决策，也不碰别的应用：看界面、合成输入是电脑操作辅助进程的事，想下一步
// 做什么是 Python 那边的事。这里只有三样必须住在一个 .app 里的东西——
//   · 全局快捷键（按下 / 松开都要知道，才能"按住说话"）；
//   · 麦克风与语音识别（系统按 .app 记授权）；
//   · 一张不抢焦点的浮窗（抢了焦点，"当前应用"就变成我们自己了）。
// 与 Python 之间是本地 unix socket 上一行一个 JSON，两个方向都是。

import AppKit
import AVFoundation
import Carbon.HIToolbox
import ImageIO
import ServiceManagement
import Speech
import os

// MARK: - 记录

/// 卡片不进截图，出了问题外人看不到屏幕上显示了什么；所以关键的几步都往一个本地文件里记一行。
/// 只记发生了什么，不记用户说的话的内容（只记字数）。
enum Journal {
    static let path = NSHomeDirectory() + "/Library/Logs/XiaoyuLive.log"
    private static let queue = DispatchQueue(label: "app.xiaoyu.live.journal")
    private static let stamp: DateFormatter = {
        let formatter = DateFormatter()
        formatter.dateFormat = "MM-dd HH:mm:ss.SSS"
        return formatter
    }()

    static func note(_ text: String) {
        let line = "\(stamp.string(from: Date())) \(text)\n"
        queue.async {
            guard let data = line.data(using: .utf8) else { return }
            if let handle = FileHandle(forWritingAtPath: path) {
                //  超过 1 MB 就从头再记：这是排障用的，不是档案
                if handle.seekToEndOfFile() > 1 << 20 { handle.truncateFile(atOffset: 0) }
                handle.write(data)
                handle.closeFile()
            } else {
                FileManager.default.createFile(atPath: path, contents: data, attributes: [.posixPermissions: 0o600])
            }
        }
    }
}

// MARK: - 与 Python 的连接

/// 只服务一个客户端：新连接进来就顶掉旧的（重启 Python 那边不必先重启这个应用）。
final class Link {
    private let path: String
    private var listener: Int32 = -1
    private var client: Int32 = -1
    private var generation = 0
    private let queue = DispatchQueue(label: "app.xiaoyu.live.link")
    private let writeLock = NSLock()
    var onMessage: (([String: Any]) -> Void)?
    var onConnection: ((Bool) -> Void)?

    init(path: String) { self.path = path }

    func start() throws {
        let directory = (path as NSString).deletingLastPathComponent
        try FileManager.default.createDirectory(atPath: directory, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        unlink(path)
        listener = socket(AF_UNIX, SOCK_STREAM, 0)
        guard listener >= 0 else { throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno)) }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        guard bytes.count < MemoryLayout.size(ofValue: address.sun_path) else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(ENAMETOOLONG))
        }
        withUnsafeMutableBytes(of: &address.sun_path) { raw in
            for (index, byte) in bytes.enumerated() { raw[index] = byte }
        }
        let size = socklen_t(MemoryLayout<sockaddr_un>.size)
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(listener, $0, size) }
        }
        guard bound == 0, listen(listener, 2) == 0 else { throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno)) }
        //  只有本用户能连：谁连上谁就能让卡片显示任意文字、冒充用户说话
        chmod(path, 0o600)
        queue.async { [weak self] in self?.acceptLoop() }
    }

    func stop() {
        if listener >= 0 { close(listener) }
        writeLock.lock()
        generation += 1
        if client >= 0 { shutdown(client, SHUT_RDWR) }
        client = -1
        writeLock.unlock()
        unlink(path)
    }

    private func acceptLoop() {
        while true {
            let fd = accept(listener, nil, nil)
            if fd < 0 { return }
            var on: Int32 = 1
            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
            writeLock.lock()
            let previous = client
            client = fd
            generation += 1
            let current = generation
            if previous >= 0 {
                //  告诉被顶掉的那个"有新的来了"：它据此退出，而不是当成断线又连回来，两边互相顶
                let notice = Array("{\"type\":\"replaced\"}\n".utf8)
                _ = notice.withUnsafeBytes { write(previous, $0.baseAddress, $0.count) }
                shutdown(previous, SHUT_RDWR) // readLoop 统一 close，避免重复关闭已复用的描述符
            }
            writeLock.unlock()
            deliver(current) { self.onConnection?(true) }
            DispatchQueue.global().async { [weak self] in self?.readLoop(fd, current) }
        }
    }

    // 换后台后，主队列中还没处理的旧消息也必须作废，避免重新点亮金环。
    private func deliver(_ id: Int, _ action: @escaping () -> Void) {
        DispatchQueue.main.async {
            self.writeLock.lock()
            let current = self.generation == id
            self.writeLock.unlock()
            if current { action() }
        }
    }

    private func readLoop(_ fd: Int32, _ id: Int) {
        var pending = Data()
        var chunk = [UInt8](repeating: 0, count: 8192)
        while true {
            let count = read(fd, &chunk, chunk.count)
            if count <= 0 { break }
            pending.append(contentsOf: chunk[0..<count])
            //  一行超过 1 MB 不是我们的协议：丢掉这条连接，不无限攒
            if pending.count > 1 << 20 { break }
            while let newline = pending.firstIndex(of: 0x0A) {
                let line = pending.subdata(in: pending.startIndex..<newline)
                pending.removeSubrange(pending.startIndex...newline)
                guard let object = try? JSONSerialization.jsonObject(with: line),
                      let message = object as? [String: Any] else { continue }
                if message["type"] as? String == "watch", message["on"] as? Bool == false {
                    // 已收到的关闭指令要排在新后台同步偏好之前，接管后才到的旧指令仍然丢弃。
                    writeLock.lock()
                    if generation == id { DispatchQueue.main.async { self.onMessage?(message) } }
                    writeLock.unlock()
                } else {
                    deliver(id) { self.onMessage?(message) }
                }
            }
        }
        writeLock.lock()
        let current = client == fd
        if current { client = -1 }
        writeLock.unlock()
        close(fd)
        if current { deliver(id) { self.onConnection?(false) } }
    }

    func send(_ message: [String: Any]) {
        guard var data = try? JSONSerialization.data(withJSONObject: message) else { return }
        data.append(0x0A)
        writeLock.lock(); defer { writeLock.unlock() }
        guard client >= 0 else { return }
        data.withUnsafeBytes { raw in
            var offset = 0
            while offset < raw.count {
                let written = write(client, raw.baseAddress! + offset, raw.count - offset)
                if written <= 0 { return }
                offset += written
            }
        }
    }
}

// MARK: - 界面语言

/// 给用户看和听的话用中文还是英文。跟系统的首选语言走：中文系统用中文，其余一律英文。
/// 菜单里可以点名一种（偏好 language = zh / en），改了要重开才生效——菜单和卡片都是启动时建好的。
/// 排障记录不分语言，一直是中文；给模型的提示词也是，后台另加一句交代它用什么语言对用户说话。
enum L {
    static var chosen: String {
        let value = UserDefaults.standard.string(forKey: "language") ?? ""
        return value == "zh" || value == "en" ? value : ""
    }
    static let english: Bool = {
        switch chosen {
        case "en": return true
        case "zh": return false
        default: return !(Locale.preferredLanguages.first ?? "zh").lowercased().hasPrefix("zh")
        }
    }()
    static func t(_ zh: String, _ en: String) -> String { english ? en : zh }
}

// MARK: - 接通时的问候

/// 接通语音要等三四秒，这几秒里先放一句问候。声音是后台提前用和对话同一个嗓音合成好、存在本机的，
/// 所以按下说话键立刻就能放，不用等网络。中文按时段随机挑一句。英文优先沿用过场的录音。没有备好的文件就不出声。
final class Greeter {
    static var enabled: Bool {
        get { (UserDefaults.standard.object(forKey: "greeting") as? Bool) ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "greeting") }
    }
    private let folder = URL(fileURLWithPath: NSHomeDirectory() + "/Library/Application Support/xiaoyu/live", isDirectory: true)
        .appendingPathComponent(L.t("greetings", "greetings/en"), isDirectory: true)
    private var player: AVAudioPlayer?

    static func period(_ hour: Int) -> String {
        switch hour {
        case 5..<12: return "morning"
        case 12..<18: return "afternoon"
        case 18..<23: return "evening"
        default: return "night"
        }
    }

    /// 挑一句：声音文件和它的文字。没备好返回 nil。
    func pick() -> (file: URL, text: String)? {
        guard Greeter.enabled else { return nil }
        // 减少动态效果或过场不可用时，英文仍用同一条录音。没有随包音轨才取缓存。
        if L.english, let sound = Wake.readySound { return (sound, "Xiaoyu here.") }
        let prefix = Greeter.period(Calendar.current.component(.hour, from: Date())) + "-"
        let files = ((try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? [])
            .filter { $0.pathExtension == "wav" && $0.lastPathComponent.hasPrefix(prefix) }
        guard let file = files.randomElement() else { return nil }
        let text = (try? String(contentsOf: file.deletingPathExtension().appendingPathExtension("txt"), encoding: .utf8)) ?? ""
        return (file, text.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    /// 放一句，返回它的文字（给屏幕上显示用）；没放成返回 nil。
    @discardableResult
    func play(silent: Bool) -> String? {
        guard Greeter.enabled else { return nil }
        let prefix = Greeter.period(Calendar.current.component(.hour, from: Date())) + "-"
        let files = ((try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? [])
            .filter { $0.pathExtension == "wav" && $0.lastPathComponent.hasPrefix(prefix) }
        guard let file = files.randomElement() else { return nil }
        let text = (try? String(contentsOf: file.deletingPathExtension().appendingPathExtension("txt"), encoding: .utf8)) ?? ""
        if !silent, let player = try? AVAudioPlayer(contentsOf: file) {
            self.player = player
            player.volume = 1
            player.play()
        }
        return text.isEmpty ? nil : text
    }

    /// 语音接通了：问候还没放完就很快收掉，别让它和她真正开口叠在一起，也别被麦克风收进去。
    func settle() {
        guard let player, player.isPlaying else { return }
        player.setVolume(0, fadeDuration: 0.25)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { player.stop() }
    }

    func stop() { player?.stop() }
}

/// 唤醒的过场「一羽初醒」：按下说话键到真的能听，中间有三到五秒。这几秒里桌面柔和地暗下来，星光聚成羽毛，
/// 羽毛化开成小羽，她闭着眼等；云端真的接通了她才睁眼——睁眼就是「可以说话了」的信号。
///
/// 三段素材（wake/make.py 从原始视频切出来的），接缝是同一帧：
///   opening 放一遍 → waiting 循环到接通为止 → ready 放一遍后收起。
/// 走到哪一段只看真实的接通状态，没有固定的计时：接通得早，剩下的快放过去；接通得晚，闭眼那段一直循环。
/// 不抢键盘焦点、不拦鼠标；不出现在截图里。素材缺了、放不出来，调用方退回只有卡片的老样子。
final class Wake {
    // 和界面共用同一次语言选择。整组片段、静帧与音轨在同一目录下，缺片只在同语言内降档。
    private static let folder = Bundle.main.resourceURL?.appendingPathComponent(L.t("wake", "wake/en"), isDirectory: true)
    static var enabled: Bool {
        get { (UserDefaults.standard.object(forKey: "wakeAnimation") as? Bool) ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "wakeAnimation") }
    }
    /// 同语种的两档共用提示音和问候，经对话的放音通道播放。
    static let readySound: URL? = {
        guard let url = folder?.appendingPathComponent("ready.wav"), FileManager.default.isReadableFile(atPath: url.path) else { return nil }
        return url
    }()

    /// 整组预检通过后才放进缓存。两档各自保留预解码首帧，同一轮的后续片段也从这一组创建。
    private struct Clips {
        let size: CGSize
        let poster: CGImage?
        let opening, waiting, ready: AVURLAsset

        static func load(from folder: URL, size: CGSize) async -> Clips? {
            let first = folder.appendingPathComponent("first.png")
            var still: CGImage?
            if FileManager.default.isReadableFile(atPath: first.path), let source = CGImageSourceCreateWithURL(first as CFURL, nil),
               let image = CGImageSourceCreateImageAtIndex(source, 0, [kCGImageSourceShouldCacheImmediately: true] as CFDictionary),
               CGImageSourceGetStatusAtIndex(source, 0) == .statusComplete,
               image.width == Int(size.width), image.height == Int(size.height) {
                still = image
            }
            // 老包没有 1080p 静帧时仍能直接播放。额外的 4K 包缺任何一件都不用。
            guard still != nil || size.width == 1920 else { return nil }
            func clip(_ name: String) async throws -> AVURLAsset? {
                let url = folder.appendingPathComponent(name + ".mov")
                guard FileManager.default.isReadableFile(atPath: url.path) else { return nil }
                let asset = AVURLAsset(url: url)
                let (playable, tracks, duration) = try await asset.load(.isPlayable, .tracks, .duration)
                guard playable, duration.seconds.isFinite, duration.seconds > 0,
                      let video = tracks.first(where: { $0.mediaType == .video }) else { return nil }
                let (pixels, decodable) = try await video.load(.naturalSize, .isDecodable)
                return decodable && pixels == size ? asset : nil
            }
            guard let opening = try? await clip("opening"), let waiting = try? await clip("waiting"),
                  let ready = try? await clip("ready") else { return nil }
            return Clips(size: size, poster: still, opening: opening, waiting: waiting, ready: ready)
        }

        func item(_ segment: KeyPath<Clips, AVURLAsset>) -> AVPlayerItem {
            let made = AVPlayerItem(asset: self[keyPath: segment])
            made.audioTimePitchAlgorithm = .timeDomain
            return made
        }
    }
    private var hd: Clips?
    private var uhd: Clips?
    private var currentClips: Clips?

    private let panel: NSPanel
    private let scrim = CALayer()
    // 桌面遮罩铺满屏幕，人物和状态条用同一套视频坐标，避免原片的字露出来。
    private let artwork = CALayer()
    private let video = AVPlayerLayer()
    private let poster = CALayer()
    private let vertical = CAGradientLayer()
    private let horizontal = CAGradientLayer()
    private var scale: CGFloat { artwork.bounds.width / 1920 }
    static func movieRect(in bounds: CGRect) -> CGRect {
        let x = bounds.width / 1920, y = bounds.height / 1080
        // 相对旧版铺满缩至 70%。超宽或竖屏再限幅，保留头顶和状态条。
        let factor = min(0.70 * max(x, y), min(x, y))
        return CGRect(x: bounds.midX - 960 * factor, y: bounds.midY - 540 * factor,
                      width: 1920 * factor, height: 1080 * factor)
    }
    /// 视频的蒙版：一团中间实、四周渐渐化开的椭圆。视频是深色底的，靠它融进暗下来的桌面，不露矩形的边。
    /// 开头只罩住羽毛那一小片，人物成形时张开
    private let veil = CAGradientLayer()
    private let pill = CATextLayer()
    private let pillBack = CALayer()
    private var player: AVQueuePlayer?
    private var watching: NSKeyValueObservation?
    private var itemWatch: NSKeyValueObservation?
    private var observers: [NSObjectProtocol] = []
    private var run = 0
    private var began = Date()
    private var wantReady = false
    private var awake = false
    private var readyItem: AVPlayerItem?
    private var waitingItems: Set<ObjectIdentifier> = []
    private(set) var active = false
    /// 演示时让它能被录屏录到；平时不进截图和录屏
    var capturable = false { didSet { panel.sharingType = capturable ? .readOnly : .none } }

    /// 她开始睁眼的那一刻（ready 那段开始放）：这时放提示音和问候
    var onAwake: (() -> Void)?
    /// 过场收完了：交回给顶上的卡片
    var onFinished: (() -> Void)?
    /// 放不出来：调用方退回老样子
    var onBroken: (() -> Void)?

    init() {
        panel = NSPanel(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.level = .statusBar
        panel.sharingType = .none
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        let view = NSView()
        view.wantsLayer = true
        panel.contentView = view
        //  桌面暗下来：不是全黑，留着看得出原来在干什么
        scrim.backgroundColor = NSColor(calibratedRed: 0.012, green: 0.02, blue: 0.075, alpha: 0.66).cgColor
        video.videoGravity = .resizeAspect
        pillBack.backgroundColor = NSColor(calibratedRed: 0.03, green: 0.05, blue: 0.13, alpha: 1).cgColor
        pillBack.borderColor = NSColor(calibratedWhite: 1, alpha: 0.16).cgColor
        pillBack.borderWidth = 1
        pill.fontSize = 13
        pill.font = NSFont.systemFont(ofSize: 13, weight: .medium)
        pill.alignmentMode = .center
        pill.foregroundColor = NSColor(calibratedWhite: 1, alpha: 0.92).cgColor
        let solid = { (alpha: CGFloat) in NSColor(calibratedWhite: 0, alpha: alpha).cgColor }
        veil.type = .radial
        veil.colors = [solid(1), solid(1), solid(0.86), solid(0.6), solid(0.3), solid(0.1), solid(0)]
        veil.locations = [0, 0.46, 0.58, 0.7, 0.82, 0.92, 1]
        veil.startPoint = CGPoint(x: 0.5, y: 0.5)
        veil.endPoint = CGPoint(x: 1, y: 1)
        // 缩小后四边都落在桌面内。独立羽化画幅边界，不降低眼睛和头发的对比度。
        for edge in [vertical, horizontal] {
            edge.colors = [solid(0), solid(1), solid(1), solid(0)]
            edge.locations = [0, 0.09, 0.91, 1]
        }
        horizontal.startPoint = CGPoint(x: 0, y: 0.5)
        horizontal.endPoint = CGPoint(x: 1, y: 0.5)
        vertical.mask = horizontal
        video.mask = vertical
        artwork.mask = veil
        artwork.addSublayer(video)
        artwork.addSublayer(poster)
        for layer in [scrim, artwork, pillBack, pill] { view.layer?.addSublayer(layer) }
    }

    /// 预热不依赖启动时的屏幕。两档并行读取，按键、循环和接通时只访问内存。
    @MainActor
    func preload() async {
        guard let folder = Wake.folder else { return }
        guard Wake.enabled else { return }
        guard Wake.readySound != nil else { return }
        async let standard = Clips.load(from: folder, size: CGSize(width: 1920, height: 1080))
        async let high = Clips.load(from: folder.appendingPathComponent("4k", isDirectory: true), size: CGSize(width: 3840, height: 2160))
        hd = await standard
        uhd = await high
    }

    /// 以缩放、限幅后的 16:9 画幅计算实际输出像素，避免直接按屏幕分辨率判断。
    static func displayPixels(for rect: CGRect, backingScale: CGFloat) -> CGSize {
        CGSize(width: (rect.width * backingScale).rounded(.up), height: (rect.height * backingScale).rounded(.up))
    }

    private func stamp(_ what: String) {
        Journal.note("唤醒过场：\(what)（按键后 \(Int(Date().timeIntervalSince(began) * 1000)) 毫秒）")
    }

    /// 按下说话键那一刻调。放不了返回 false。
    @discardableResult
    func begin(pressedAt: Date, muted: Bool, label: String) -> Bool {
        finish(animated: false)
        guard Wake.enabled, !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion else { return false }
        //  出现在用户正在用的那块屏幕上：鼠标在哪块就是哪块
        let mouse = NSEvent.mouseLocation
        guard let screen = NSScreen.screens.first(where: { $0.frame.contains(mouse) }) ?? NSScreen.main ?? NSScreen.screens.first else { return false }
        let bounds = CGRect(origin: .zero, size: screen.frame.size)
        let rect = Wake.movieRect(in: bounds)
        let pixels = Wake.displayPixels(for: rect, backingScale: screen.backingScaleFactor)
        let prefer4K = pixels.width > 1920 || pixels.height > 1080
        guard let clips = prefer4K ? (uhd ?? hd) : hd else { return false }
        currentClips = clips
        let opening = clips.item(\.opening), first = clips.item(\.waiting), second = clips.item(\.waiting)
        run += 1
        let mine = run
        began = pressedAt
        wantReady = false
        awake = false
        readyItem = nil
        waitingItems = [ObjectIdentifier(first), ObjectIdentifier(second)]
        active = true

        panel.setFrame(screen.frame, display: false)
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        scrim.frame = bounds
        artwork.frame = rect
        video.contentsScale = screen.backingScaleFactor
        poster.contentsScale = screen.backingScaleFactor
        poster.contents = clips.poster
        for layer in [poster, video, vertical, horizontal] { layer.frame = artwork.bounds }
        poster.isHidden = false
        scrim.opacity = 0
        veil.frame = veilFrame(grown: false, bounds: artwork.bounds)
        panel.contentView?.layer?.removeAnimation(forKey: "out")
        panel.contentView?.layer?.opacity = 1
        pillBack.opacity = 0; pill.opacity = 0
        CATransaction.commit()
        say(L.t("正在接通…  再按 \(label) 取消", "Connecting…  press \(label) again to cancel"), glide: false)
        panel.orderFrontRegardless()
        let fade = CABasicAnimation(keyPath: "opacity")
        fade.fromValue = 0; fade.toValue = 1; fade.duration = 0.28
        scrim.opacity = 1
        scrim.add(fade, forKey: "in")
        if poster.contents != nil {
            CATransaction.flush()
            stamp("开场静帧已提交")
        }

        let queue = AVQueuePlayer(items: [opening, first, second])
        queue.actionAtItemEnd = .advance
        queue.automaticallyWaitsToMinimizeStalling = false
        queue.isMuted = muted
        queue.volume = 0.85
        player = queue
        video.player = queue
        let centre = NotificationCenter.default
        observers.append(centre.addObserver(forName: .AVPlayerItemFailedToPlayToEndTime, object: nil, queue: .main) { [weak self] note in
            guard let self, let item = note.object as? AVPlayerItem,
                  item === opening || item === self.readyItem || self.waitingItems.contains(ObjectIdentifier(item)) else { return }
            self.failed(mine, error: note.userInfo?[AVPlayerItemFailedToPlayToEndTimeErrorKey] as? Error)
        })
        observers.append(centre.addObserver(forName: .AVPlayerItemDidPlayToEndTime, object: nil, queue: .main) { [weak self] note in
            guard let self, self.run == mine, self.active, let ended = note.object as? AVPlayerItem else { return }
            if ended === self.readyItem {
                self.stamp("收起")
                self.finish(animated: true)
                self.onFinished?()
            }
        })
        watchFailure(of: opening, run: mine)
        watching = queue.observe(\.currentItem, options: [.new]) { [weak self] _, _ in
            DispatchQueue.main.async { self?.advanced(mine) }
        }
        // 预解码静帧与播放器分别计时。只在主线程认领本轮第一次就绪通知。
        frameWatch = video.observe(\.isReadyForDisplay, options: [.initial, .new]) { [weak self] layer, _ in
            guard layer.isReadyForDisplay else { return }
            DispatchQueue.main.async {
                guard let self, self.run == mine, self.active, self.frameWatch != nil else { return }
                self.frameWatch = nil
                CATransaction.begin()
                CATransaction.setDisableActions(true)
                self.poster.isHidden = true
                CATransaction.commit()
                self.stamp("视频首帧就绪")
                self.choreograph(bounds: self.artwork.bounds)
            }
        }
        queue.play()
        let fallback = prefer4K && uhd == nil ? "，4K 不可用，回退 1080p" : ""
        let choice = "屏幕 \(Int(screen.frame.width))×\(Int(screen.frame.height)) @\(screen.backingScaleFactor)x，画幅 \(Int(pixels.width))×\(Int(pixels.height)) px，素材 \(Int(clips.size.width))×\(Int(clips.size.height))\(fallback)"
        stamp("开始，" + choice)
        if capturable { print(choice) }
        return true
    }
    private var frameWatch: NSKeyValueObservation?

    /// 首帧解码就失败时，不一定有「没能放到结尾」通知。
    private func watchFailure(of item: AVPlayerItem, run mine: Int) {
        itemWatch = item.observe(\.status, options: [.initial, .new]) { [weak self] item, _ in
            guard item.status == .failed else { return }
            DispatchQueue.main.async { self?.failed(mine, error: item.error) }
        }
    }

    private func failed(_ mine: Int, error: Error?) {
        guard run == mine, active else { return }
        stamp("放不出来：\(error?.localizedDescription ?? "?")")
        // 播到一半不换档，回到原有卡片。后续唤醒避开失败的 4K 包，也不把问候重复播放一次。
        if currentClips?.size.width == 3840 { uhd = nil }
        let greeted = awake
        finish(animated: true)
        if greeted { onFinished?() } else { onBroken?() }
    }

    /// 排到了下一段。
    private func advanced(_ mine: Int) {
        guard run == mine, active, let queue = player else { return }
        guard let now = queue.currentItem else { return }
        watchFailure(of: now, run: mine)
        if now.status == .failed { return }
        if now === readyItem {
            //  她开始抬头、睁眼：回到正常速度，提示音和问候从这一刻起
            guard !awake else { return }
            awake = true
            // 收尾淡出时停在微笑那一帧，避免切回排在后面的闭眼片段。
            queue.actionAtItemEnd = .pause
            queue.rate = 1
            stamp("睁眼")
            onAwake?()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.28) { [weak self] in
                guard let self, self.run == mine, self.active else { return }
                self.say(L.t("可以说话了", "Go ahead, I'm listening"), lit: true)
            }
            return
        }
        guard waitingItems.contains(ObjectIdentifier(now)) else { return }
        if wantReady {
            //  接通时已经排在后面的那一段还没来得及换掉（极少见）：这里补上
            splice()
        } else if queue.items().count < 2, let clips = currentClips {
            //  还没接通：闭眼那段再接一遍，一直等下去
            let more = clips.item(\.waiting)
            waitingItems.insert(ObjectIdentifier(more))
            queue.insert(more, after: nil)
        }
    }

    /// 云端和麦克风都真的好了：让她睁眼。正在放的那一段快放过去，后面直接接睁眼那段。
    func ready() {
        guard active, !wantReady else { return }
        wantReady = true
        stamp("接通了，让她睁眼")
        splice()
    }

    private func splice() {
        guard let queue = player, let current = queue.currentItem, readyItem == nil, let clips = currentClips else { return }
        // 临近接缝时，播放器可能已经在切到下一段，但 currentItem 还是旧值。
        // 此时改队列会漏掉睁眼通知，等 advanced 在下一段开头再接。保留原本的后续片段，
        // 只插入 ready，避免删除正在过渡的片段。
        let remaining = current.duration.seconds - current.currentTime().seconds
        if remaining.isFinite && remaining < 0.20 && queue.items().count > 1 { return }
        let awake = clips.item(\.ready)
        readyItem = awake
        queue.insert(awake, after: current)
        // 提前接通时，蒙版、原生状态条和画面一起提速。
        queue.rate = 2
        if !waitingItems.contains(ObjectIdentifier(current)), frameWatch == nil {
            choreograph(bounds: artwork.bounds)
        }
    }

    /// 取消、出错、或者放完了。
    func finish(animated: Bool) {
        guard active || panel.isVisible else { return }
        let wasActive = active
        active = false
        run += 1
        let mine = run
        observers.forEach { NotificationCenter.default.removeObserver($0) }
        observers = []
        watching = nil
        itemWatch = nil
        frameWatch = nil
        settle()
        let queue = player
        player = nil
        currentClips = nil
        readyItem = nil
        waitingItems = []
        let close = { [weak self] in
            guard let self, self.run == mine else { return }
            queue?.pause()
            queue?.removeAllItems()
            self.video.player = nil
            self.panel.orderOut(nil)
        }
        guard animated, wasActive, let layer = panel.contentView?.layer else { close(); return }
        //  声音先收住，画面淡出
        queue?.volume = 0
        let fade = CABasicAnimation(keyPath: "opacity")
        fade.fromValue = layer.presentation()?.opacity ?? 1
        fade.toValue = 0
        fade.duration = 0.45
        fade.timingFunction = CAMediaTimingFunction(name: .easeOut)
        layer.opacity = 0
        layer.add(fade, forKey: "out")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.47, execute: close)
    }

    /// 蒙版罩多大（坐标是视频里的像素）：grown=false 只罩羽毛那一片，true 罩住整个人物。
    private func veilFrame(grown: Bool, bounds: CGRect) -> CGRect {
        let centre = grown ? CGPoint(x: 900, y: 500) : CGPoint(x: 960, y: 450)
        let half = grown ? CGSize(width: 1040, height: 860) : CGSize(width: 620, height: 520)
        let fill = bounds.width / 1920
        return CGRect(x: bounds.midX + (centre.x - 960 - half.width) * fill, y: bounds.midY - (centre.y - 540 + half.height) * fill,
                      width: half.width * 2 * fill, height: half.height * 2 * fill)
    }

    /// 视频出第一帧时按播放时间一次排好，由渲染层驱动。
    ///   蒙版 1.5 → 2.7 秒张开（羽毛化开、人物成形）；
    ///   状态条 0.28 秒出现，0.85 → 2.2 秒从羽毛下面滑到人物下面（和视频里原来那条同一条路线，一直盖着它）。
    private func choreograph(bounds: CGRect) {
        let speed = Double(max(1, player?.rate ?? 1))
        let zero = CACurrentMediaTime() - (player?.currentTime().seconds ?? 0) / speed
        let small = veilFrame(grown: false, bounds: bounds), large = veilFrame(grown: true, bounds: bounds)
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        veil.frame = large
        pillBack.opacity = 1; pill.opacity = 1
        CATransaction.commit()
        func add(_ layer: CALayer, _ path: String, from: Any, to: Any, at: Double, lasting: Double, additive: Bool = false) {
            let move = CABasicAnimation(keyPath: path)
            move.fromValue = from; move.toValue = to
            move.beginTime = zero + at / speed
            move.duration = lasting / speed
            move.isAdditive = additive
            move.fillMode = .backwards
            move.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            layer.add(move, forKey: "wake-" + path)
        }
        add(veil, "bounds.size", from: NSValue(size: small.size), to: NSValue(size: large.size), at: 1.5, lasting: 1.2)
        add(veil, "position", from: NSValue(point: CGPoint(x: small.midX, y: small.midY)), to: NSValue(point: CGPoint(x: large.midX, y: large.midY)), at: 1.5, lasting: 1.2)
        for layer in [pillBack, pill] {
            add(layer, "opacity", from: 0, to: 1, at: 0.28, lasting: 0.1)
            add(layer, "position.y", from: 192 * scale, to: 0, at: 0.85, lasting: 1.35, additive: true)
        }
    }

    private func settle() {
        for layer in [veil, pillBack, pill] as [CALayer] { for key in layer.animationKeys() ?? [] where key.hasPrefix("wake-") { layer.removeAnimation(forKey: key) } }
    }

    // 状态条随界面语言显示，从 678 滑到 870。中文需盖住原片提示，英文使用无字母片。
    private func say(_ text: String, lit: Bool = false, glide: Bool = true) {
        let bounds = scrim.bounds
        let centreX = bounds.midX
        let fromTop = bounds.midY + (870 - 540) * scale
        let size = max(14, 21 * scale)
        let font = NSFont.systemFont(ofSize: size, weight: .medium)
        let width = max(300 * scale, ceil((text as NSString).size(withAttributes: [.font: font]).width) + 44 * scale)
        let height = max(38, 84 * scale)
        CATransaction.begin()
        if glide { CATransaction.setAnimationDuration(0.25) } else { CATransaction.setDisableActions(true) }
        pillBack.frame = CGRect(x: centreX - width / 2, y: bounds.height - fromTop - height / 2, width: width, height: height)
        pillBack.cornerRadius = height / 2
        pillBack.borderColor = (lit ? NSColor(calibratedRed: 0.45, green: 0.95, blue: 0.9, alpha: 0.6) : NSColor(calibratedWhite: 1, alpha: 0.16)).cgColor
        pill.frame = CGRect(x: centreX - width / 2, y: bounds.height - fromTop - size * 0.68, width: width, height: size * 1.36)
        pill.font = font
        pill.fontSize = size
        // 文字直接切换，避免旧的「正在接通」与新提示短暂重叠。
        CATransaction.setDisableActions(true)
        pill.string = text
        pill.contentsScale = panel.screen?.backingScaleFactor ?? 2
        CATransaction.commit()
    }
}

// MARK: - 看屏幕的羽毛

/// 监控开关的两段透明过场。每组 15 帧，只保留当前和下一组。
private enum WatchArt {
    static let frameSize = CGSize(width: 320, height: 192)
    static let fps = 60.0
    // 三枚角标不含文字，始终共用。只有开关过场带语言。
    static func image(_ name: String, folder: String = "watch") -> CGImage? {
        guard let url = Bundle.main.resourceURL?.appendingPathComponent(folder).appendingPathComponent(name + ".png"),
              let source = CGImageSourceCreateWithURL(url as CFURL, nil) else { return nil }
        return CGImageSourceCreateImageAtIndex(source, 0, [kCGImageSourceShouldCacheImmediately: true] as CFDictionary)
    }

    struct Clip {
        static let groupSize = 15
        let opening: Bool
        var count: Int { opening ? 81 : 79 }
        func sheet(_ group: Int) -> CGImage? {
            let name = opening ? "open" : "close"
            guard let image = WatchArt.image("\(name)-\(group)", folder: L.t("watch", "watch/en")),
                  image.width == 5 * 640, image.height == 3 * 384 else { return nil }
            return image
        }
        func frame(_ index: Int, in sheet: CGImage) -> CGImage? {
            guard (0..<count).contains(index) else { return nil }
            let cell = index % Self.groupSize
            return sheet.cropping(to: CGRect(x: cell % 5 * 640, y: cell / 5 * 384, width: 640, height: 384))
        }
    }

    static func panel(_ size: CGSize) -> NSPanel {
        let panel = NSPanel(contentRect: CGRect(origin: .zero, size: size),
                            styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.level = .statusBar
        panel.sharingType = .none
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        return panel
    }

    static var screen: NSScreen? {
        let mouse = NSEvent.mouseLocation
        return NSScreen.screens.first(where: { $0.frame.contains(mouse) }) ?? NSScreen.main ?? NSScreen.screens.first
    }
    static var motion: Bool { !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion }
}

private final class WatchFilm: NSView {
    private let decoder = DispatchQueue(label: "app.xiaoyu.live.watch", qos: .userInitiated)
    private var pending: DispatchWorkItem?
    private var sheets: [Int: CGImage] = [:]
    private var run = 0
    private var timer: Timer?
    private var frameImage: CGImage?

    override func draw(_ dirtyRect: NSRect) {
        guard let context = NSGraphicsContext.current?.cgContext else { return }
        context.clear(bounds)
        if let frameImage { context.draw(frameImage, in: bounds) }
    }

    func cancel() {
        run += 1
        pending?.cancel()
        pending = nil
        timer?.invalidate()
        timer = nil
        frameImage = nil
        sheets.removeAll()
        window?.orderOut(nil)
    }

    func play(_ opening: Bool, on screen: NSScreen) {
        window?.setFrameOrigin(CGPoint(x: round(screen.frame.midX - bounds.midX),
                                       y: round(screen.frame.minY + screen.frame.height * 0.539 - bounds.midY)))
        load(WatchArt.Clip(opening: opening), group: 0)
    }

    private func load(_ clip: WatchArt.Clip, group: Int) {
        guard pending == nil, sheets[group] == nil, group * WatchArt.Clip.groupSize < clip.count else { return }
        let current = run
        let job = DispatchWorkItem { [weak self] in
            let sheet = clip.sheet(group)
            DispatchQueue.main.async { [weak self] in
                guard let self, self.run == current else { return }
                self.pending = nil
                guard let sheet else { self.cancel(); Journal.note("监控过场素材不可用"); return }
                self.sheets[group] = sheet
                if group == 0 { self.begin(clip) }
            }
        }
        pending = job
        decoder.async(execute: job)
    }

    private func begin(_ clip: WatchArt.Clip) {
        let start = CACurrentMediaTime()
        let timer = Timer(timeInterval: 1 / WatchArt.fps, repeats: true) { [weak self] timer in
            guard let self else { timer.invalidate(); return }
            let index = Int(((CACurrentMediaTime() - start) * WatchArt.fps).rounded())
            guard index < clip.count, WatchArt.motion else { self.cancel(); return }
            let group = index / WatchArt.Clip.groupSize
            // 主线程偶尔错过几帧时直接追到当前时间，不补播，也不在主线程等解码。
            guard let sheet = self.sheets[group] else { self.load(clip, group: group); return }
            if let oldest = self.sheets.keys.min(), oldest < group { self.sheets.removeValue(forKey: oldest) }
            self.frameImage = clip.frame(index, in: sheet)
            self.needsDisplay = true
            self.load(clip, group: group + 1)
        }
        self.timer = timer
        timer.fire()
        if timer.isValid {
            window?.orderFrontRegardless()
            RunLoop.main.add(timer, forMode: .common)
        }
    }
}

/// 角标立刻跟随授权，独立于过场。只有实际取屏的请求会调用 looking(true)。
final class WatchBadge {
    static var on: Bool {
        get { !held && ((UserDefaults.standard.object(forKey: "watchScreen") as? Bool) ?? true) }
        set { held = false; UserDefaults.standard.set(newValue, forKey: "watchScreen") }
    }
    /// 只在这一次运行里关着，不记进偏好：钥匙串到了前台时的自动关闭用它。用户自己开关一次就解除；
    /// 重开羽瞳后回到他自己上次选的（没选过就是开）
    static var held = false
    private let panel = WatchArt.panel(CGSize(width: 52, height: 52))
    private let centre = WatchArt.panel(WatchArt.frameSize)
    private let film = WatchFilm(frame: CGRect(origin: .zero, size: WatchArt.frameSize))
    private let icon = CALayer(), ring = CAShapeLayer(), ripple = CAShapeLayer()
    private let idle = WatchArt.image("idle"), active = WatchArt.image("active"), off = WatchArt.image("off")
    private var enabled = false
    private var fade: DispatchWorkItem?

    init() {
        centre.contentView = film
        guard let view = panel.contentView else { return }
        view.wantsLayer = true
        icon.frame = CGRect(x: 10, y: 10, width: 32, height: 32)
        icon.contentsScale = 3
        ripple.frame = icon.frame
        ripple.path = CGPath(ellipseIn: icon.bounds, transform: nil)
        ripple.strokeColor = NSColor(srgbRed: 0.60, green: 0.90, blue: 1, alpha: 1).cgColor
        ripple.fillColor = nil
        ripple.lineWidth = 0.8
        ripple.opacity = 0
        ripple.contentsScale = 3
        view.layer?.addSublayer(ripple)
        view.layer?.addSublayer(icon)

        // 原稿的金弧和亮点单独转，羽毛本身保持静止。
        ring.frame = icon.bounds
        let arc = CGMutablePath()
        arc.addArc(center: CGPoint(x: 16, y: 16), radius: 13.8, startAngle: 0, endAngle: -26 / 13.8, clockwise: true)
        ring.path = arc
        ring.strokeColor = NSColor(srgbRed: 0.984, green: 0.776, blue: 0.463, alpha: 1).cgColor
        ring.fillColor = nil
        ring.lineWidth = 1.85
        ring.lineCap = .round
        ring.contentsScale = 3
        ring.isHidden = true
        let pin = CALayer()
        pin.frame = CGRect(x: 28.35, y: 14.55, width: 2.9, height: 2.9)
        pin.cornerRadius = 1.45
        pin.backgroundColor = NSColor(srgbRed: 1, green: 0.973, blue: 0.824, alpha: 1).cgColor
        ring.addSublayer(pin)
        icon.addSublayer(ring)
    }

    private func place(_ screen: NSScreen) {
        let area = screen.visibleFrame
        panel.setFrameOrigin(CGPoint(x: area.minX + 1, y: area.maxY - 52))
    }

    func relayout() {
        film.cancel()
        if panel.isVisible, let screen = WatchArt.screen { place(screen) }
    }

    private func paint(_ reading: Bool) {
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        icon.contents = enabled ? (reading ? active : idle) : off
        ring.removeAllAnimations()
        ring.isHidden = !reading
        if reading && WatchArt.motion {
            let spin = CABasicAnimation(keyPath: "transform.rotation.z")
            spin.fromValue = 0
            spin.toValue = -2 * Double.pi
            spin.duration = 360.0 / 215
            spin.repeatCount = .infinity
            ring.add(spin, forKey: "spin")
        }
        CATransaction.commit()
    }

    func looking(_ reading: Bool) {
        guard enabled else { return }
        if reading, let screen = WatchArt.screen { place(screen) }
        paint(reading)
    }

    func hide() {
        fade?.cancel()
        fade = nil
        film.cancel()
        enabled = false
        paint(false)
        icon.removeAllAnimations()
        ripple.removeAllAnimations()
        panel.orderOut(nil)
    }

    func show(_ on: Bool, animated: Bool = false) {
        hide()
        guard let screen = WatchArt.screen else { return }
        enabled = on
        place(screen)
        paint(false)
        panel.orderFrontRegardless()
        if animated && WatchArt.motion {
            film.play(on, on: screen)
            if on {
                let lift = CAKeyframeAnimation(keyPath: "transform.scale")
                lift.values = [1, 1.18, 1]
                lift.duration = 0.47
                lift.calculationMode = .cubic
                icon.add(lift, forKey: "lift")
                let expand = CABasicAnimation(keyPath: "transform.scale")
                expand.fromValue = 1
                expand.toValue = 1.5
                expand.duration = 0.48
                ripple.add(expand, forKey: "expand")
                let light = CABasicAnimation(keyPath: "opacity")
                light.fromValue = 0.9
                light.toValue = 0
                light.duration = 0.48
                ripple.add(light, forKey: "light")
            } else {
                let dim = CAKeyframeAnimation(keyPath: "opacity")
                dim.values = [1, 1, 0]
                dim.keyTimes = [0, 0.736, 1]
                dim.duration = 1.29
                dim.fillMode = .forwards
                dim.isRemovedOnCompletion = false
                icon.add(dim, forKey: "dim")
            }
        }
        if !on {
            let job = DispatchWorkItem { [weak self] in self?.panel.orderOut(nil) }
            fade = job
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.29, execute: job)
        }
    }

    /// 离线出图只画自己的图层，不上屏、不开监控、不接后台。
    static func render(to folder: URL) {
        func save(_ image: CGImage?, _ name: String) {
            guard let image else { return }
            let bitmap = NSBitmapImageRep(cgImage: image)
            try? bitmap.representation(using: .png, properties: [:])?.write(to: folder.appendingPathComponent(name + ".png"))
        }
        for opening in [true, false] {
            let clip = WatchArt.Clip(opening: opening)
            for index in [10, 22, 34, 48, 64, 76] {
                guard let sheet = clip.sheet(index / WatchArt.Clip.groupSize) else { continue }
                save(clip.frame(index, in: sheet), "watch-\(opening ? "open" : "close")-\(index)")
            }
        }
        let badge = WatchBadge()
        for name in ["on", "reading", "off"] {
            badge.enabled = name != "off"
            badge.paint(false)
            badge.looking(name != "on")
            guard let context = CGContext(data: nil, width: 96, height: 96, bitsPerComponent: 8, bytesPerRow: 0,
                                          space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { continue }
            context.scaleBy(x: 3, y: 3)
            badge.icon.render(in: context)
            save(context.makeImage(), "badge-" + name)
        }
    }
}

// MARK: - 应用包里自带的那一套（独立安装版）

/// 独立安装版把 Python 运行时、后台脚本和电脑操作的辅助应用都带在应用包里，不要求这台电脑先装小羽。
/// 代码各带各的，状态只有一份：配置与密钥读写小羽的用户配置目录，辅助应用全机只装一份。
/// 从源码构建的应用包里没有这些东西，下面的路径都是 nil，一切照旧。
enum Bundled {
    /// 隔离模式跑：不读 PYTHON* 环境变量、不进用户的 site-packages；不往应用包里写字节码（写了签名就对不上了）
    static let flags = ["-I", "-u", "-B"]
    static var python: String? {
        guard let path = Bundle.main.resourceURL?.appendingPathComponent("runtime/bin/python3").path,
              FileManager.default.isExecutableFile(atPath: path) else { return nil }
        return path
    }
    static func script(_ name: String) -> String? {
        guard let path = Bundle.main.resourceURL?.appendingPathComponent("backend/\(name)").path,
              FileManager.default.fileExists(atPath: path) else { return nil }
        return path
    }
    static var available: Bool { python != nil && script("live.py") != nil }
    static var helper: URL? {
        let url = Bundle.main.bundleURL.appendingPathComponent("Contents/Helpers/\(HelperInstall.name)", isDirectory: true)
        return FileManager.default.fileExists(atPath: url.path) ? url : nil
    }
    /// 后台的工作目录：不能是应用包（只读），也不该是用户碰巧所在的某个目录（那里的 .env 会被读进来）
    static var workDirectory: String {
        let path = NSHomeDirectory() + "/Library/Application Support/xiaoyu/live"
        try? FileManager.default.createDirectory(atPath: path, withIntermediateDirectories: true)
        return path
    }

    /// 跑一次 backend/setup.py：查密钥配没配、把密钥写进小羽的用户配置。返回退出码与它说的话。
    static func setup(_ arguments: [String], input: String? = nil) -> (status: Int32, output: String) {
        guard let python, let script = script("setup.py") else { return (127, L.t("应用包里没有运行时", "the app bundle has no runtime")) }
        let child = Process()
        child.executableURL = URL(fileURLWithPath: python)
        child.arguments = flags + [script] + arguments
        child.currentDirectoryURL = URL(fileURLWithPath: workDirectory, isDirectory: true)
        let out = Pipe(), feed = Pipe()
        child.standardOutput = out
        child.standardError = out
        child.standardInput = feed
        do { try child.run() } catch { return (127, error.localizedDescription) }
        if let input, let data = input.data(using: .utf8) { feed.fileHandleForWriting.write(data) }
        feed.fileHandleForWriting.closeFile()
        let data = out.fileHandleForReading.readDataToEndOfFile()
        child.waitUntilExit()
        return (child.terminationStatus, String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines))
    }
}

/// 电脑操作的辅助应用全机只装一份，小羽的命令行和羽瞳共用，系统里的「辅助功能」「屏幕录制」授权也只认这一份。
/// 应用包里带着一份；这台电脑上没有，或者装着的比带来的旧，才装过去。从不降级，也不动更新的那份。
enum HelperInstall {
    static let name = "Xiaoyu Computer Use.app"
    static let bundleID = "app.xiaoyu.computer-use"
    private static var support: URL {
        URL(fileURLWithPath: NSHomeDirectory() + "/Library/Application Support/xiaoyu/computer-use", isDirectory: true)
    }

    private static func build(_ app: URL) -> Int? {
        guard let info = NSDictionary(contentsOf: app.appendingPathComponent("Contents/Info.plist")) else { return nil }
        return (info["CFBundleVersion"] as? String).flatMap { Int($0) }
    }

    /// 返回一句给排障记录的话；什么都不用做时返回 nil
    static func ensure() -> String? {
        guard let source = Bundled.helper, let mine = build(source) else { return nil }
        let files = FileManager.default
        //  与小羽找辅助应用的次序一致：先是它自己的目录，再是 ~/Applications、/Applications
        let places = [support, URL(fileURLWithPath: NSHomeDirectory() + "/Applications", isDirectory: true),
                      URL(fileURLWithPath: "/Applications", isDirectory: true)].map { $0.appendingPathComponent(name, isDirectory: true) }
        var target = places[0]
        if let existing = places.first(where: { files.fileExists(atPath: $0.path) }) {
            //  读不出版本号的当作最旧：那是版本号还没开始记的时候构建的
            let theirs = build(existing) ?? 0
            if theirs >= mine { return nil }
            //  /Applications 里的那份不一定有权限换；装进小羽自己的目录，那里排在前面
            if files.isWritableFile(atPath: existing.deletingLastPathComponent().path) { target = existing }
        }
        for app in NSRunningApplication.runningApplications(withBundleIdentifier: bundleID) { app.forceTerminate() }
        do {
            try files.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
            if files.fileExists(atPath: target.path) { try files.removeItem(at: target) }
            try files.copyItem(at: source, to: target)
            return "辅助应用：已装到 \(target.path)（构建号 \(mine)）"
        } catch {
            return "辅助应用：没装上（\(error.localizedDescription)）"
        }
    }
}

// MARK: - 后台进程

/// 看屏幕、调模型的那一半是个 Python 进程。以前要用户自己在终端里把它跑起来，浮窗才连得上；
/// 现在浮窗起来后发现没人连，就自己把它拉起来，退出时一起带走，中途死了再拉。
/// 用哪条命令拉有两种：独立安装版用应用包里自带的运行时和后台（见 Bundled）；从源码构建安装的，
/// 命令是安装时写进偏好的（`backend` 一个数组：解释器和脚本的绝对路径；`backendDir` 工作目录）。
/// 偏好里写了就以偏好为准，开发时可以让装好的应用跑源码里的后台。
/// 别的进程（比如开发时手动跑的那个）连上来时不跟它抢。
final class Backend {
    static let log = NSHomeDirectory() + "/Library/Logs/XiaoyuLive-backend.log"
    private static var override: [String] { UserDefaults.standard.stringArray(forKey: "backend") ?? [] }
    /// 现在用的是不是应用包里自带的那一套
    static var bundled: Bool { override.isEmpty && Bundled.available }
    static var command: [String] {
        if !override.isEmpty { return override }
        guard let python = Bundled.python, let script = Bundled.script("live.py") else { return [] }
        return [python] + Bundled.flags + [script]
    }
    static var configured: Bool { !command.isEmpty }
    /// 真的动手，还是只演练
    static var act: Bool {
        get { (UserDefaults.standard.object(forKey: "act") as? Bool) ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "act") }
    }
    private var process: Process?
    private var startedAt = Date.distantPast
    private var quick = 0
    private var quitting = false
    private var restarting = false
    /// 现在该不该有我们自己的后台：有别的进程连着就不该
    var wanted: () -> Bool = { true }
    var onTrouble: ((String) -> Void)?
    var running: Bool { process?.isRunning ?? false }

    func start() {
        guard !running, !quitting else { return }
        var command = Backend.command
        guard let program = command.first else { return }
        guard FileManager.default.isExecutableFile(atPath: program) else {
            onTrouble?(Backend.bundled ? L.t("后台起不来：应用包里的运行时不完整（\(program)）。请重新下载安装羽瞳。", "The backend can't start: the runtime inside the app is incomplete (\(program)). Please download and install Xiaoyu Live again.")
                                       : L.t("后台起不来：找不到 \(program)。重新运行一次安装（build.py --install）。", "The backend can't start: \(program) was not found. Run the install again (build.py --install)."))
            return
        }
        let bundled = Backend.bundled
        command.removeFirst()
        //  告诉它是我们拉的：我们没了它也走，不留下来被下一个实例误当成别人的后台
        command.append("--owned")
        if Backend.act { command.append("--act") }
        command += ["--lang", L.english ? "en" : "zh"]
        if L.english, Wake.readySound != nil { command.append("--bundled-greeting") }
        for (key, flag) in [("realtimeModel", "--realtime"), ("operateModel", "--model"), ("reviewModel", "--review"), ("tolerance", "--tolerance")] {
            if let value = UserDefaults.standard.string(forKey: key), !value.isEmpty { command += [flag, value] }
        }
        let child = Process()
        child.executableURL = URL(fileURLWithPath: program)
        child.arguments = command
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONUNBUFFERED"] = "1"
        child.environment = environment
        if bundled {
            child.currentDirectoryURL = URL(fileURLWithPath: Bundled.workDirectory, isDirectory: true)
        } else if let directory = UserDefaults.standard.string(forKey: "backendDir"), !directory.isEmpty {
            child.currentDirectoryURL = URL(fileURLWithPath: directory, isDirectory: true)
        }
        if !FileManager.default.fileExists(atPath: Backend.log) { FileManager.default.createFile(atPath: Backend.log, contents: nil) }
        if let handle = FileHandle(forWritingAtPath: Backend.log) {
            //  日志别无限长：超过 2 MB 就从头写
            if handle.seekToEndOfFile() > 2 << 20 { handle.truncateFile(atOffset: 0) }
            child.standardOutput = handle
            child.standardError = handle
        }
        child.standardInput = FileHandle.nullDevice
        child.terminationHandler = { [weak self] done in DispatchQueue.main.async { self?.ended(done) } }
        do {
            try child.run()
            process = child
            startedAt = Date()
            Journal.note("后台：已拉起（进程 \(child.processIdentifier)）")
        } catch {
            onTrouble?(L.t("后台起不来：\(error.localizedDescription)", "The backend can't start: \(error.localizedDescription)"))
        }
    }

    private func ended(_ done: Process) {
        guard done === process else { return }
        process = nil
        Journal.note("后台：退出了（状态 \(done.terminationStatus)）")
        if quitting { return }
        if restarting {
            restarting = false
            start()
            return
        }
        //  一启动就退出，连着三次：多半是配置问题，再拉也没用
        quick = Date().timeIntervalSince(startedAt) < 15 ? quick + 1 : 0
        if quick >= 3 {
            onTrouble?(L.t("后台连着三次一启动就退出，不再重试。日志在 ~/Library/Logs/XiaoyuLive-backend.log；修好后从菜单里「重启后台」。", "The backend quit right after starting three times in a row, so I stopped retrying. The log is at ~/Library/Logs/XiaoyuLive-backend.log; once it is fixed, choose \"Restart backend\" from the menu."))
            return
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in
            guard let self, self.wanted() else { return }
            self.start()
        }
    }

    func restart() {
        quick = 0
        if let process, process.isRunning {
            restarting = true
            process.terminate()
        } else {
            start()
        }
    }

    func stop() {
        quitting = true
        if let process, process.isRunning { process.terminate() }
    }
}

/// 今天用了多少。只记数量，不折算成钱：各家模型的单价会变，这里记错了比不记更糟。
enum Usage {
    private static var today: String {
        let format = DateFormatter()
        format.dateFormat = "yyyy-MM-dd"
        return format.string(from: Date())
    }
    private static func roll() {
        let defaults = UserDefaults.standard
        if defaults.string(forKey: "usageDay") != today {
            defaults.set(today, forKey: "usageDay")
            defaults.set(0, forKey: "usageRequests")
            defaults.set(0.0, forKey: "usageVoice")
        }
    }
    static func add(requests: Int = 0, voice: Double = 0) {
        roll()
        let defaults = UserDefaults.standard
        defaults.set(defaults.integer(forKey: "usageRequests") + requests, forKey: "usageRequests")
        defaults.set(defaults.double(forKey: "usageVoice") + voice, forKey: "usageVoice")
    }
    static var summary: String {
        roll()
        let defaults = UserDefaults.standard
        let minutes = defaults.double(forKey: "usageVoice") / 60
        return L.t("今天：看屏幕的模型请求 \(defaults.integer(forKey: "usageRequests")) 次 · 语音对话 ", "Today: \(defaults.integer(forKey: "usageRequests")) screen-model requests · voice ") + String(format: "%.1f", minutes) + L.t(" 分钟", " min")
    }
}

// MARK: - 全局快捷键

/// Carbon 的热键既不要「输入监控」也不要「辅助功能」授权，还能分别报按下与松开。
final class HotKeys {
    static let shared = HotKeys()
    private var handlers: [UInt32: (Bool) -> Void] = [:]
    private var refs: [UInt32: EventHotKeyRef] = [:]
    private var installed = false

    private func install() {
        guard !installed else { return }
        installed = true
        var types = [EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed)),
                     EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyReleased))]
        InstallEventHandler(GetApplicationEventTarget(), { _, event, _ in
            guard let event else { return noErr }
            var id = EventHotKeyID()
            GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID), nil,
                              MemoryLayout<EventHotKeyID>.size, nil, &id)
            let pressed = GetEventKind(event) == UInt32(kEventHotKeyPressed)
            HotKeys.shared.handlers[id.id]?(pressed)
            return noErr
        }, types.count, &types, nil, nil)
    }

    @discardableResult
    func register(id: UInt32, key: Int, modifiers: Int, handler: @escaping (Bool) -> Void) -> Bool {
        install()
        unregister(id: id)
        var ref: EventHotKeyRef?
        let hotKeyID = EventHotKeyID(signature: OSType(0x58594C56), id: id)  // 'XYLV'
        let status = RegisterEventHotKey(UInt32(key), UInt32(modifiers), hotKeyID, GetApplicationEventTarget(), 0, &ref)
        guard status == noErr, let ref else { return false }
        refs[id] = ref
        handlers[id] = handler
        return true
    }

    func unregister(id: UInt32) {
        if let ref = refs.removeValue(forKey: id) { UnregisterEventHotKey(ref) }
        handlers[id] = nil
    }
}

/// 说话键写成 `option+space` 这样的文字（默认就是它），可用 defaults 改：
/// `defaults write app.xiaoyu.live shortcut ctrl+shift+space`
/// 至少要一个修饰键：光一个字母或空格当全局热键，会让这个键在所有应用里失灵。
struct Shortcut {
    //  两个键、单手好按。⌥Space 系统没有占用（只是在输入框里打一个不换行空格）；被别的应用占了会提示换一个
    static let fallback = "option+space"
    let key: Int
    let modifiers: Int
    let label: String

    private static let modifierTable: [(names: [String], mask: Int, symbol: String)] = [
        (["ctrl", "control"], controlKey, "⌃"), (["option", "opt", "alt"], optionKey, "⌥"),
        (["shift"], shiftKey, "⇧"), (["cmd", "command"], cmdKey, "⌘"),
    ]
    private static let keyTable: [String: (Int, String)] = [
        "space": (kVK_Space, "Space"), "return": (kVK_Return, "Return"), "tab": (kVK_Tab, "Tab"),
        "f1": (kVK_F1, "F1"), "f2": (kVK_F2, "F2"), "f3": (kVK_F3, "F3"), "f4": (kVK_F4, "F4"),
        "f5": (kVK_F5, "F5"), "f6": (kVK_F6, "F6"), "f7": (kVK_F7, "F7"), "f8": (kVK_F8, "F8"),
        "f9": (kVK_F9, "F9"), "f10": (kVK_F10, "F10"), "f11": (kVK_F11, "F11"), "f12": (kVK_F12, "F12"),
        "a": (kVK_ANSI_A, "A"), "b": (kVK_ANSI_B, "B"), "d": (kVK_ANSI_D, "D"), "e": (kVK_ANSI_E, "E"),
        "g": (kVK_ANSI_G, "G"), "j": (kVK_ANSI_J, "J"), "k": (kVK_ANSI_K, "K"), "l": (kVK_ANSI_L, "L"),
        "m": (kVK_ANSI_M, "M"), "u": (kVK_ANSI_U, "U"), "x": (kVK_ANSI_X, "X"), "y": (kVK_ANSI_Y, "Y"),
        ";": (kVK_ANSI_Semicolon, ";"), "`": (kVK_ANSI_Grave, "`"), ".": (kVK_ANSI_Period, "."),
    ]

    static func parse(_ text: String) -> Shortcut? {
        var modifiers = 0
        var symbols = ""
        var key: (Int, String)?
        for part in text.lowercased().split(separator: "+").map({ $0.trimmingCharacters(in: .whitespaces) }) {
            if let entry = modifierTable.first(where: { $0.names.contains(part) }) {
                if modifiers & entry.mask == 0 { symbols += entry.symbol }
                modifiers |= entry.mask
            } else if let found = keyTable[part], key == nil {
                key = found
            } else {
                return nil
            }
        }
        guard let key, modifiers != 0 else { return nil }
        return Shortcut(key: key.0, modifiers: modifiers, label: symbols + key.1)
    }

    /// 配置里写的那个；写错了就用默认的，并把写错的原文带回去好告诉用户。
    static func configured() -> (Shortcut, String?) {
        let wanted = UserDefaults.standard.string(forKey: "shortcut") ?? ""
        if !wanted.isEmpty {
            if let parsed = parse(wanted) { return (parsed, nil) }
            return (parse(fallback)!, wanted)
        }
        return (parse(fallback)!, nil)
    }
}

// MARK: - 听写

/// 按下开始录、松开结束：用系统的语音识别，机器支持就只在本机识别，声音不出这台电脑。
final class Dictation {
    private let engine = AVAudioEngine()
    private var recognizer: SFSpeechRecognizer?
    private var request: SFSpeechAudioBufferRecognitionRequest?
    private var task: SFSpeechRecognitionTask?
    private var latest = ""
    private var finished = false
    private var generation = 0
    var onPartial: ((String) -> Void)?
    var onFinal: ((String) -> Void)?
    var onProblem: ((String) -> Void)?
    private(set) var onDevice = false

    static func locale() -> Locale {
        if let wanted = UserDefaults.standard.string(forKey: "speechLocale"), !wanted.isEmpty { return Locale(identifier: wanted) }
        //  菜单里点名了界面语言而系统是另一种：听写和念出声跟界面走，不然中文系统上选了英文还按中文听
        let system = (Locale.preferredLanguages.first ?? "zh-CN").lowercased()
        if L.chosen == "en", !system.hasPrefix("en") { return Locale(identifier: "en-US") }
        if L.chosen == "zh", !system.hasPrefix("zh") { return Locale(identifier: "zh-CN") }
        //  系统首选语言常带脚本码（zh-Hans-CN），识别器按 语言-地区 登记：折掉中间那段
        let parts = (Locale.preferredLanguages.first ?? "zh-CN").split(separator: "-")
        return Locale(identifier: parts.count >= 3 ? "\(parts[0])-\(parts[parts.count - 1])" : parts.joined(separator: "-"))
    }

    /// 两项授权都要：麦克风（取声音）与语音识别（转文字）。回调在主线程。
    static func authorize(_ done: @escaping (String?) -> Void) {
        SFSpeechRecognizer.requestAuthorization { status in
            guard status == .authorized else {
                DispatchQueue.main.async { done(L.t("没有「语音识别」授权。到 系统设置 → 隐私与安全性 → 语音识别 里为 Xiaoyu Live 打开。", "Speech Recognition isn't allowed. Turn it on for Xiaoyu Live in System Settings → Privacy & Security → Speech Recognition.")) }
                return
            }
            AVCaptureDevice.requestAccess(for: .audio) { granted in
                DispatchQueue.main.async {
                    done(granted ? nil : L.t("没有「麦克风」授权。到 系统设置 → 隐私与安全性 → 麦克风 里为 Xiaoyu Live 打开。", "Microphone access isn't allowed. Turn it on for Xiaoyu Live in System Settings → Privacy & Security → Microphone."))
                }
            }
        }
    }

    func start() {
        stopEngine()
        generation += 1
        let mine = generation
        latest = ""
        finished = false
        let recognizer = SFSpeechRecognizer(locale: Dictation.locale()) ?? SFSpeechRecognizer()
        guard let recognizer, recognizer.isAvailable else {
            onProblem?(L.t("这台 Mac 上「\(Dictation.locale().identifier)」的语音识别现在不可用。", "Speech recognition for \(Dictation.locale().identifier) isn't available on this Mac right now."))
            return
        }
        self.recognizer = recognizer
        Journal.note("开始听：语言 \(recognizer.locale.identifier)，本机识别可用=\(recognizer.supportsOnDeviceRecognition)")
        let request = SFSpeechAudioBufferRecognitionRequest()
        request.shouldReportPartialResults = true
        onDevice = recognizer.supportsOnDeviceRecognition
        request.requiresOnDeviceRecognition = onDevice
        self.request = request
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            onProblem?(L.t("没有可用的麦克风输入。", "No microphone input is available."))
            return
        }
        input.removeTap(onBus: 0)
        input.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak request] buffer, _ in
            request?.append(buffer)
        }
        engine.prepare()
        do { try engine.start() } catch {
            input.removeTap(onBus: 0)
            onProblem?(L.t("麦克风启动失败：\(error.localizedDescription)", "The microphone failed to start: \(error.localizedDescription)"))
            return
        }
        task = recognizer.recognitionTask(with: request) { [weak self] result, error in
            DispatchQueue.main.async {
                guard let self, self.generation == mine else { return }
                if let result {
                    self.latest = result.bestTranscription.formattedString
                    if result.isFinal { self.deliver() } else { self.onPartial?(self.latest) }
                } else if let error {
                    //  没听到话也会以错误收尾：手里有多少算多少
                    let detail = error as NSError
                    Journal.note("识别器报错：\(detail.domain) \(detail.code) \(detail.localizedDescription)")
                    if detail.domain == "kLSRErrorDomain" && detail.code == 201 {
                        //  系统的语音识别挂在「听写」开关下面：授权给了也没用，开关没开识别器一启动就退
                        self.finished = true
                        self.cancel()
                        self.onProblem?(L.t("系统的「听写」没有打开，羽瞳听不了。到 系统设置 → 键盘 → 听写 打开它（不必设快捷键），再按一次说话键。", "macOS Dictation is off, so Xiaoyu Live can't hear you. Turn it on in System Settings → Keyboard → Dictation (no shortcut needed), then press the talk key again."))
                        return
                    }
                    self.deliver()
                }
            }
        }
    }

    /// 松开快捷键：停止取声音，等识别器把最后几个字交出来；等太久就用手里的。
    func finish() {
        guard request != nil else { return }
        stopEngine()
        request?.endAudio()
        let mine = generation
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            guard let self, self.generation == mine else { return }
            self.deliver()
        }
    }

    func cancel() {
        generation += 1
        stopEngine()
        task?.cancel()
        task = nil
        request = nil
    }

    private func stopEngine() {
        if engine.isRunning {
            engine.stop()
            engine.inputNode.removeTap(onBus: 0)
        }
    }

    private func deliver() {
        guard !finished else { return }
        finished = true
        task?.cancel()
        task = nil
        request = nil
        onFinal?(latest.trimmingCharacters(in: .whitespacesAndNewlines))
    }
}

// MARK: - 录音（云端识别用）

/// 只管把麦克风的声音录成一段 16 kHz 单声道 WAV，并报出音量。转文字不在这里做：
/// 录好的文件交给小羽那一侧，由它发给云端的语音识别。不经过系统的听写，所以不要求
/// 打开系统的「听写」开关；代价是这段声音会离开这台电脑。
final class Recorder {
    private let engine = AVAudioEngine()
    private let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!
    private let queue = DispatchQueue(label: "app.xiaoyu.live.recorder")
    private var pcm = Data()
    private var generation = 0
    //  一段话最长录这么多字节（约 60 秒）：忘了提交也不会一直攒
    private let limit = 16000 * 2 * 60
    /// 每块声音的音量（dBFS），主线程
    var onLevel: ((Float) -> Void)?
    /// 录完了：文件位置与时长（秒）。太短就给 nil。主线程
    var onClip: ((URL?, Double) -> Void)?
    var onProblem: ((String) -> Void)?

    static let folder = URL(fileURLWithPath: NSHomeDirectory() + "/Library/Application Support/xiaoyu/live/clips", isDirectory: true)

    func start() {
        stopEngine()
        generation += 1
        let mine = generation
        queue.sync { pcm = Data() }
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0, let converter = AVAudioConverter(from: format, to: target) else {
            onProblem?(L.t("没有可用的麦克风输入。", "No microphone input is available."))
            return
        }
        input.removeTap(onBus: 0)
        input.installTap(onBus: 0, bufferSize: 2048, format: format) { [weak self] buffer, _ in
            self?.take(buffer, converter, mine)
        }
        engine.prepare()
        do { try engine.start() } catch {
            input.removeTap(onBus: 0)
            onProblem?(L.t("麦克风启动失败：\(error.localizedDescription)", "The microphone failed to start: \(error.localizedDescription)"))
        }
    }

    private func take(_ buffer: AVAudioPCMBuffer, _ converter: AVAudioConverter, _ mine: Int) {
        var level: Float = -100
        let frames = Int(buffer.frameLength)
        if let channels = buffer.floatChannelData, frames > 0 {
            var sum: Float = 0
            for index in 0..<frames { let value = channels[0][index]; sum += value * value }
            level = 10 * log10(max(sum / Float(frames), 1e-10))
        }
        let capacity = AVAudioFrameCount(Double(frames) * 16000 / buffer.format.sampleRate) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: capacity) else { return }
        var fed = false
        var problem: NSError?
        converter.convert(to: out, error: &problem) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true
            status.pointee = .haveData
            return buffer
        }
        if let samples = out.int16ChannelData, out.frameLength > 0 {
            let chunk = Data(bytes: samples[0], count: Int(out.frameLength) * 2)
            queue.async { [weak self] in
                guard let self, self.generation == mine, self.pcm.count < self.limit else { return }
                self.pcm.append(chunk)
            }
        }
        DispatchQueue.main.async { [weak self] in
            guard let self, self.generation == mine else { return }
            self.onLevel?(level)
        }
    }

    func finish() {
        stopEngine()
        let mine = generation
        queue.async { [weak self] in
            guard let self, self.generation == mine else { return }
            let data = self.pcm
            self.pcm = Data()
            let seconds = Double(data.count) / 32000
            var url: URL?
            if seconds >= 0.3 {
                let folder = Recorder.folder
                try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                let file = folder.appendingPathComponent(UUID().uuidString + ".wav")
                if FileManager.default.createFile(atPath: file.path, contents: Recorder.wav(data), attributes: [.posixPermissions: 0o600]) { url = file }
            }
            DispatchQueue.main.async {
                guard self.generation == mine else {
                    if let url { try? FileManager.default.removeItem(at: url) }
                    return
                }
                self.onClip?(url, seconds)
            }
        }
    }

    func cancel() {
        generation += 1
        stopEngine()
        queue.async { [weak self] in self?.pcm = Data() }
    }

    private func stopEngine() {
        if engine.isRunning {
            engine.stop()
            engine.inputNode.removeTap(onBus: 0)
        }
    }

    private static func wav(_ pcm: Data) -> Data {
        var data = Data()
        func put32(_ value: UInt32) { withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) } }
        func put16(_ value: UInt16) { withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) } }
        data.append(contentsOf: Array("RIFF".utf8)); put32(UInt32(36 + pcm.count))
        data.append(contentsOf: Array("WAVEfmt ".utf8)); put32(16); put16(1); put16(1)
        put32(16000); put32(32000); put16(2); put16(16)
        data.append(contentsOf: Array("data".utf8)); put32(UInt32(pcm.count))
        data.append(pcm)
        return data
    }
}

// MARK: - 实时语音

/// 一条到实时语音模型的连接：麦克风的声音一直送过去，模型直接出声回话，被打断就停。
/// 它只管听和说；要动手时它调用工具，由外面交给小羽去做。
/// 凭证是小羽那一侧临时签发的短期凭证，长期密钥不到这个进程里来——全双工的那一类模型除外：
/// 它没有短期凭证，密钥只能交过来，这边只放在内存里，不落盘、不进排障记录。
/// 开着回声消除：不然它会把自己说的话再听进去。
final class Realtime {
    struct Call { let id: String; let name: String; let arguments: [String: Any] }
    /// 全双工方式下，打字交办的事用这个记号代替"交出去"的编号
    static let typedCall = "typed"

    //  每次对话用新的引擎：开过回声消除的引擎留着旧的收放格式，复用容易起不来
    // 创建、配置、播放和销毁都走同一条串行音频队列。空闲时不访问 inputNode，
    // 第一次访问也可能同步等硬件，不能放在按键和画面之间。
    private var engine: AVAudioEngine?
    private var player = AVAudioPlayerNode()
    // 主线程负责换代，音频队列和收音回调只在锁内读写几个标量，不持锁操作设备。
    private struct CaptureState {
        var generation = 0
        var playingUntil = Date.distantPast
        var heardBuffers = 0
        /// 真的转成了能送出去的声音的块数：回调来了不等于有声音可送
        var goodBuffers = 0
    }
    private let capture = OSAllocatedUnfairLock(initialState: CaptureState())
    private var generation: Int { capture.withLock { $0.generation } }
    private var playingUntil: Date {
        get { capture.withLock { $0.playingUntil } }
        set { capture.withLock { $0.playingUntil = newValue } }
    }

    /// 不联网、不发声音，只看收放音起不起得来、麦克风有没有声音进来。结果写进排障记录。
    /// 照真实对话那样起音频（含设备变化后的续起与重起），但不连云端、不发送任何声音，只数收到多少块。
    /// 给排查「某种耳机下听不到」用：XiaoyuLive --selftest-capture [秒数]
    func capturetest(seconds: Double) {
        capture.withLock { $0.generation += 1 }
        let mine = generation
        Journal.note("收音自检：开始，\(Int(seconds)) 秒")
        startDevices(mine)
        let end = Date().addingTimeInterval(seconds)
        var last = -1
        while Date() < end {
            RunLoop.current.run(until: Date().addingTimeInterval(1))
            let (heard, good) = capture.withLock { ($0.heardBuffers, $0.goodBuffers) }
            if good != last { Journal.note("收音自检：收音回调 \(heard) 次，转出声音 \(good) 块"); last = good }
        }
        stop()
        Thread.sleep(forTimeInterval: 0.5)
        Journal.note("收音自检：结束")
    }

    func selftest() {
        //  开回声消除时连起两次：对话是反复开的。两种不混着试——开过回声消除之后，同一个进程里
        //  不开的那种起不来（反过来失败一次也一样），那是系统的行为，不是这里要查的
        let wanted = (UserDefaults.standard.object(forKey: "echoCancel") as? Bool) ?? true
        for cancel in (wanted ? [true, true] : [false]) {
            capture.withLock { $0.heardBuffers = 0; $0.generation += 1 }
            do {
                try audio.sync { try startAudio(generation, echoCancel: cancel, muted: true, checkOnly: true) }
                Thread.sleep(forTimeInterval: 1.2)
                let count = capture.withLock { $0.heardBuffers }
                Journal.note("音频自检：回声消除=\(cancel) 起来了，1.2 秒内收到 \(count) 块声音")
            } catch {
                Journal.note("音频自检：回声消除=\(cancel) 起不来：\(error.localizedDescription)")
            }
            audio.sync { teardownAudio() }
        }
        Thread.sleep(forTimeInterval: 0.3)
    }
    private let wire = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 24000, channels: 1, interleaved: true)!
    private let playback = AVAudioFormat(standardFormatWithSampleRate: 24000, channels: 1)!
    private let audio = DispatchQueue(label: "app.xiaoyu.live.realtime", qos: .userInitiated)
    private var socket: URLSessionWebSocketTask?
    private(set) var active = false

    /// 以下回调都在主线程
    var onAudioUp: (() -> Void)?
    var onSpeechStarted: (() -> Void)?
    /// 语音模型没有转交的一句话。返回 true = 上面拿去用了。
    var onIgnored: ((String) -> Bool)?
    /// 用户说的话刚成形就是一句「停」。
    var onStopWord: (() -> Void)?
    var onUserText: ((String) -> Void)?
    var onReply: ((String) -> Void)?
    /// 模型一轮说完（或决定调用工具）：带上这一轮要调用的工具
    var onTurn: (([Call]) -> Void)?
    var onClosed: ((String) -> Void)?
    /// 麦克风起来了、云端的会话也真的开始了：从这一刻起他说的话才会被听到。一次对话只叫一次
    var onReady: (() -> Void)?
    private var audioUp = false
    private var cloudUp = false
    private var readyTold = false
    private func checkReady() {
        guard active, audioUp, cloudUp, !readyTold else { return }
        readyTold = true
        Journal.note("实时语音：真的能听了（麦克风与云端会话都已就绪）")
        onReady?()
    }
    /// 麦克风此刻的音量（dBFS），给小标上的波形用
    var onLevel: ((Float) -> Void)?
    var isDuplex: Bool { duplex }
    /// 不出声：模型照常回话，只是这边不放出来，话看屏幕上的字
    var silent = false {
        didSet {
            let muted = silent
            audio.async { [weak self] in self?.player.volume = muted ? 0 : 1 }
        }
    }

    /// 对话开着时用户打了一句字：当成他说的一句话交给模型。全双工的那一类不收文字，调用方自己分路。
    func sendText(_ text: String) {
        send(["type": "conversation.item.create",
              "item": ["type": "message", "role": "user", "content": [["type": "input_text", "text": text]]]])
        send(["type": "response.create"])
    }

    //  全双工的那一类模型走另一套接口：没有工具，只会说"这件事交出去"，交出去时不带任务内容，
    //  要求得从它听到的那句话里取。下面这些只在那种方式下用，都只在主线程上动
    private var duplex = false
    private var heardText = ""
    private var heardAt = Date.distantPast
    private var answered = false
    private var shownHeard = ""
    private var saidText = ""
    private var quietTimer: Timer?
    private var saidTimer: Timer?
    private var delegationTimer: Timer?
    private var oddEvents: Set<String> = []
    /// 这次对话里送出去的声音最响到多少分贝。「她没反应」时靠它分清是没收到声音，还是收到了没听懂
    private(set) var peakLevel: Float = -120
    /// 这次对话一共送出去多少块声音
    private(set) var sentChunks = 0
    /// 这次对话里音频重起了几次（只在音频队列上动）
    private var audioRestarts = 0
    /// 每起一次音频加一：晚到的检查靠它认出「我要看的那一次已经被换掉了」
    private var audioEpoch = 0
    private var configObserver: NSObjectProtocol?
    private var tapBlock: AVAudioNodeTapBlock?

    /// session 不为空就是全双工的那一类：连上先发会话配置，等对面说开始了再送声音。
    func start(secret: String, model: String, session: [String: Any]? = nil) {
        stop()
        let mine = generation
        duplex = session != nil
        peakLevel = -120; sentChunks = 0
        audioUp = false; cloudUp = false; readyTold = false
        heardText = ""; saidText = ""; shownHeard = ""; answered = false; oddEvents = []
        guard let url = URL(string: duplex ? "wss://api.openai.com/v1/live/sessions" : "wss://api.openai.com/v1/realtime?model=\(model)") else { return }
        var request = URLRequest(url: url)
        request.setValue("Bearer \(secret)", forHTTPHeaderField: "Authorization")
        let task = URLSession.shared.webSocketTask(with: request)
        socket = task
        task.resume()
        active = true
        receive(mine, from: task)
        if let session { send(["type": "session.start", "event_id": "start", "session": session]) }
        startDevices(mine)
    }

    /// 仅用于离线演示。不创建连接，收音回调只计数，不转换、保存或发送声音。
    func checkDevicesForDemo() {
        stop()
        capture.withLock { $0.heardBuffers = 0 }
        startDevices(generation, checkOnly: true)
    }

    var checkedBuffers: Int { capture.withLock { $0.heardBuffers } }

    private func startDevices(_ mine: Int, checkOnly: Bool = false) {
        //  默认开系统的回声消除，起不来再退一步。注意它失败一次之后，同一个进程里普通的收放音也会
        //  跟着起不来（要重开应用），所以留了关掉它的开关：defaults write app.xiaoyu.live echoCancel -bool false
        let tryCancel = (UserDefaults.standard.object(forKey: "echoCancel") as? Bool) ?? true
        let muted = silent
        audio.async { [weak self] in
            guard let self else { return }
            self.audioRestarts = 0
            for cancel in (tryCancel ? [true, false] : [false]) {
                guard self.generation == mine else { return }
                do {
                    if !checkOnly { self.capture.withLock { $0.heardBuffers = 0; $0.goodBuffers = 0 } }
                    try self.startAudio(mine, echoCancel: cancel, muted: muted, checkOnly: checkOnly)
                    if !checkOnly { self.watchCapture(mine, echoCancel: cancel, muted: muted) }
                    self.main(mine) {
                        Journal.note("实时语音：音频已起，\(cancel ? "回声消除开" : (UserDefaults.standard.bool(forKey: "headphones") ? "耳机方式，一直收音" : "它说话时不收音"))")
                        self.audioUp = true
                        self.onAudioUp?()
                        self.checkReady()
                    }
                    return
                } catch {
                    self.teardownAudio()
                    guard self.generation == mine else { return }
                    Journal.note("实时语音：音频起不来（回声消除=\(cancel)）：\(error.localizedDescription)")
                }
            }
            self.fail(L.t("麦克风或扬声器起不来。", "The microphone or speaker couldn't start."), mine)
        }
    }

    /// 音频起来了不等于收得到声音。两种实测到的情况，引擎都不报错，她却成了聋子：
    /// 一是蓝牙耳机平时在听歌模式，一开麦克风才切到通话模式，系统随即通知「音频设备变了」并把引擎停掉；
    /// 二是引擎在跑，收音回调却不来，或来了转不出能送的声音。
    /// 所以起来后 1.5 秒看一眼有没有得到能送出去的声音，没有就重起；设备变了的通知另外接（见 startAudio）。
    private func watchCapture(_ mine: Int, echoCancel: Bool, muted: Bool) {
        let epoch = audioEpoch
        audio.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            //  这 1.5 秒里音频已经因为别的缘故重起过了：那一次有它自己的检查，这一次作废。
            //  不作废的话，它会看到新起的那次「还没有声音」，把刚起来的音频又拆掉
            guard let self, self.generation == mine, self.audioEpoch == epoch else { return }
            let (heard, good) = self.capture.withLock { ($0.heardBuffers, $0.goodBuffers) }
            guard good == 0 else { return }
            if self.engine != nil, self.engine?.isRunning != true {
                self.deviceChanged(mine, echoCancel: echoCancel, muted: muted)
                return
            }
            self.restartAudio(mine, echoCancel: echoCancel, muted: muted, why: "1.5 秒没得到能送出去的声音（收音回调 \(heard) 次）")
        }
    }

    /// 设备变了。拆掉重建会把麦克风放开，蓝牙耳机随即切回听歌模式，再起又要切一次、又来一次通知，没完没了；
    /// 所以先在原来的引擎上续：不放开设备，按变化后的格式把线重新接上再启动。续不上才拆掉重建。
    private func deviceChanged(_ mine: Int, echoCancel: Bool, muted: Bool) {
        dispatchPrecondition(condition: .onQueue(audio))
        guard let engine, generation == mine else { return }
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        let out = engine.outputNode.inputFormat(forBus: 0)
        if engine.isRunning {
            Journal.note("实时语音：音频设备变了，引擎还在跑（收音 \(Int(format.sampleRate)) Hz \(format.channelCount) 声道）")
            return
        }
        audioEpoch += 1
        capture.withLock { $0.heardBuffers = 0; $0.goodBuffers = 0 }
        do {
            guard format.sampleRate > 0, format.channelCount > 0 else {
                throw NSError(domain: "app.xiaoyu.live", code: 2, userInfo: [NSLocalizedDescriptionKey: "变化后没有可用的麦克风输入"])
            }
            input.removeTap(onBus: 0)
            if echoCancel { engine.connect(engine.mainMixerNode, to: engine.outputNode, format: out) }
            if let tapBlock { input.installTap(onBus: 0, bufferSize: 2400, format: nil, block: tapBlock) }
            engine.prepare()
            try engine.start()
            player.volume = muted ? 0 : 1
            player.play()
            Journal.note("实时语音：音频设备变了，原地续上（收音 \(Int(format.sampleRate)) Hz \(format.channelCount) 声道，放音 \(Int(out.sampleRate)) Hz \(out.channelCount) 声道）")
            watchCapture(mine, echoCancel: echoCancel, muted: muted)
        } catch {
            restartAudio(mine, echoCancel: echoCancel, muted: muted, why: "音频设备变了，原地续不上（\(error.localizedDescription)）")
        }
    }

    /// 头四次照原样重起（蓝牙耳机切模式实测要连着变两三回才稳）；还不行就不开回声消除；六次都不行才认输。
    private func restartAudio(_ mine: Int, echoCancel: Bool, muted: Bool, why: String) {
        dispatchPrecondition(condition: .onQueue(audio))
        guard generation == mine else { return }
        audioRestarts += 1
        guard audioRestarts <= 6 else {
            Journal.note("实时语音：\(why)，音频已经重起过 6 次，不再试")
            teardownAudio()
            fail(L.t("麦克风或扬声器起不来。", "The microphone or speaker couldn't start."), mine)
            return
        }
        let cancel = echoCancel && audioRestarts <= 4
        Journal.note("实时语音：\(why)，重起音频（第 \(audioRestarts) 次，回声消除\(cancel ? "开" : "关")）")
        teardownAudio()
        capture.withLock { $0.heardBuffers = 0; $0.goodBuffers = 0 }
        do {
            try startAudio(mine, echoCancel: cancel, muted: muted, checkOnly: false)
            watchCapture(mine, echoCancel: echoCancel, muted: muted)
        } catch {
            teardownAudio()
            guard generation == mine else { return }
            Journal.note("实时语音：重起没成：\(error.localizedDescription)")
            audio.asyncAfter(deadline: .now() + 0.5) { [weak self] in
                self?.restartAudio(mine, echoCancel: echoCancel, muted: muted, why: "上一次重起没成")
            }
        }
    }

    private func teardownAudio() {
        if let configObserver { NotificationCenter.default.removeObserver(configObserver) }
        configObserver = nil
        guard let engine else { return }
        if engine.isRunning { player.stop() }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        self.engine = nil
    }

    func stop() {
        // 先让旧回调失效。即使设备还在启动，界面也能马上取消；新一轮排在拆除之后。
        capture.withLock { $0.generation += 1 }
        active = false
        quietTimer?.invalidate(); saidTimer?.invalidate(); delegationTimer?.invalidate()
        quietTimer = nil; saidTimer = nil; delegationTimer = nil
        socket?.cancel(with: .normalClosure, reason: nil)
        socket = nil
        audio.async { [weak self] in self?.teardownAudio() }
    }

    /// 把工具的结果交回去，并让模型接着说。
    func toolOutput(_ callID: String, _ text: String, respond: Bool = true) {
        if duplex && callID == Realtime.typedCall {
            //  打字交办的事没有对应的"交出去"，结果只能让它转述
            if respond { say(L.t("刚才那件事的结果是：\(String(text.prefix(300)))", "Here is the result of what you asked: \(String(text.prefix(300)))")) }
            return
        }
        if duplex {
            //  要它说出来的用 commentary；只是让它知道、不必开口的用 thinking（也会取消它自动补的那句应答）
            send(["type": respond ? "session.commentary.append" : "session.thinking.append",
                  "event_id": UUID().uuidString, "delegation_id": callID, "content": String(text.prefix(600))])
            return
        }
        send(["type": "conversation.item.create", "item": ["type": "function_call_output", "call_id": callID, "output": text]])
        //  按键这类小动作成功了不必让它开口，交回结果就行
        if respond { send(["type": "response.create"]) }
    }

    /// 给模型补一条背景，不要它开口。
    func context(_ text: String) {
        let note = "背景信息，只是让你知道，不要念出来，也不要为它单独回话：\(text)"
        if duplex {
            send(["type": "session.instructions.append", "event_id": UUID().uuidString, "delegation_id": NSNull(), "content": note])
            return
        }
        send(["type": "conversation.item.create",
              "item": ["type": "message", "role": "system", "content": [["type": "input_text", "text": note]]]])
    }

    /// 让模型对用户说一句话（比如提醒去点确认）。
    func say(_ text: String) {
        if duplex {
            send(["type": "session.instructions.append", "event_id": UUID().uuidString, "delegation_id": NSNull(),
                  "content": "现在只对用户说下面这句话，不要加别的：\(text)"])
            return
        }
        send(["type": "response.create", "response": ["instructions": "只对用户说下面这句话，不要加别的：\(text)"]])
    }

    private func send(_ event: [String: Any]) {
        guard let socket, let data = try? JSONSerialization.data(withJSONObject: event), let text = String(data: data, encoding: .utf8) else { return }
        socket.send(.string(text)) { _ in }
    }

    /// 用对话的同一条放音通路放一段本机的声音（接通时那句问候）。走这条路，回声消除才认得它是自己放的，
    /// 不会被麦克风收回去当成用户说的话。
    func play(file url: URL) {
        let mine = generation
        audio.async { [weak self] in
            guard let self, self.generation == mine, self.engine?.isRunning == true,
                  let file = try? AVAudioFile(forReading: url), file.processingFormat == self.playback,
                  let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(file.length)),
                  (try? file.read(into: buffer)) != nil else { return }
            self.player.scheduleBuffer(buffer, completionHandler: nil)
            if !self.player.isPlaying { self.player.play() }
            self.playingUntil = max(Date(), self.playingUntil).addingTimeInterval(Double(buffer.frameLength) / 24000)
        }
    }

    private func startAudio(_ mine: Int, echoCancel: Bool, muted: Bool, checkOnly: Bool) throws {
        dispatchPrecondition(condition: .onQueue(audio))
        let engine = AVAudioEngine()
        self.engine = engine
        audioEpoch += 1
        if !checkOnly {
            //  设备变了（插拔耳机、蓝牙耳机切换听歌 / 通话模式）系统会把引擎停掉，只发这一个通知，不报错。
            //  稍等设备切稳再重起；通知是针对这个引擎的，重起之后旧引擎再来通知就不理了
            configObserver = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil) { [weak self, weak engine] _ in
                self?.audio.asyncAfter(deadline: .now() + 0.4) {
                    guard let self, let engine, self.engine === engine, self.generation == mine else { return }
                    self.deviceChanged(mine, echoCancel: echoCancel, muted: muted)
                }
            }
        }
        player = AVAudioPlayerNode()
        playingUntil = .distantPast
        let input = engine.inputNode
        //  回声消除要求收和放在同一个引擎里，并且要在碰输出那一侧之前打开
        if echoCancel {
            try input.setVoiceProcessingEnabled(true)
            //  回声消除默认会把别的应用的声音压得很低（当成通话）。这里不是通话，压到最轻
            input.voiceProcessingOtherAudioDuckingConfiguration = .init(enableAdvancedDucking: false, duckingLevel: .min)
        }
        //  开了回声消除，输出这一头的格式要在碰混音器之前就问好。先碰混音器，引擎会按混音器的默认
        //  采样率（44100）把它接到输出上，和回声消除要的采样率（跟硬件走，这里是 48000）对不上，
        //  输出单元初始化就失败（-10875）。逐种接法试出来的：只差这一个先后顺序
        guard generation == mine else { throw CancellationError() }
        let outward = echoCancel ? engine.outputNode.inputFormat(forBus: 0) : nil
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: playback)
        if let outward { engine.connect(engine.mainMixerNode, to: engine.outputNode, format: outward) }
        let format = input.outputFormat(forBus: 0)
        Journal.note("实时语音：收音格式 \(Int(format.sampleRate)) Hz \(format.channelCount) 声道，放音格式 \(Int(engine.outputNode.inputFormat(forBus: 0).sampleRate)) Hz \(engine.outputNode.inputFormat(forBus: 0).channelCount) 声道")
        guard format.sampleRate > 0 else {
            throw NSError(domain: "app.xiaoyu.live", code: 1, userInfo: [NSLocalizedDescriptionKey: "没有可用的麦克风输入"])
        }
        input.removeTap(onBus: 0)
        //  收音格式交给引擎自己定（传 nil）：引擎起来之前问到的格式不一定是硬件真正给的，
        //  拿它去装 tap，收放一体的引擎会初始化失败。转换器按实际到手的声音来建
        var converter: AVAudioConverter?
        var noiseFloor: Float = -60   // 每路收音自己的底噪，仅由它的 tap 更新
        //  头两秒各路声音的大小，记一行：多声道时只取第一路，这一行能看出第一路是不是真有声音
        var probeEnergy: [Float] = [], probeFrames = 0, probed = false
        var described = false, complained = false
        let tap: AVAudioNodeTapBlock = { [weak self] buffer, _ in
            guard let self, self.generation == mine else { return }
            self.capture.withLock { $0.heardBuffers += 1 }
            if checkOnly { return }
            //  开了回声消除，收到的是多声道：第一路是处理好的人声，其余是各个麦克风的原始声音和参考信号。
            //  只取第一路；把它们混在一起等于把回声又加回去
            var buffer = buffer
            if !described {
                described = true
                Journal.note("实时语音：第一块收音 \(buffer.format)，\(buffer.frameLength) 帧")
            }
            if !probed, let source = buffer.floatChannelData {
                let channels = Int(buffer.format.channelCount), count = Int(buffer.frameLength)
                if probeEnergy.count != channels { probeEnergy = Array(repeating: 0, count: channels); probeFrames = 0 }
                for channel in 0..<channels {
                    var sum: Float = 0
                    for index in 0..<count { let value = source[channel][index]; sum += value * value }
                    probeEnergy[channel] += sum
                }
                probeFrames += count
                if Double(probeFrames) >= buffer.format.sampleRate * 2 {
                    probed = true
                    let levels = probeEnergy.map { String(Int((10 * log10(max($0 / Float(probeFrames), 1e-12))).rounded())) }
                    Journal.note("实时语音：头两秒各路收音音量 [\(levels.joined(separator: ", "))] 分贝（只送第 1 路）")
                }
            }
            if buffer.format.channelCount > 1, let source = buffer.floatChannelData,
               let single = AVAudioFormat(standardFormatWithSampleRate: buffer.format.sampleRate, channels: 1),
               let first = AVAudioPCMBuffer(pcmFormat: single, frameCapacity: buffer.frameLength), let target = first.floatChannelData {
                first.frameLength = buffer.frameLength
                target[0].update(from: source[0], count: Int(buffer.frameLength))
                buffer = first
            }
            if converter == nil || converter?.inputFormat != buffer.format {
                converter = AVAudioConverter(from: buffer.format, to: self.wire)
                //  上面按浮点格式取第一路没取成（不是浮点格式）时还是多声道：让转换器只取第一路，
                //  否则多声道转单声道它不知道怎么混，一帧都转不出来
                if buffer.format.channelCount > 1 { converter?.channelMap = [0] }
            }
            guard let converter else {
                if !complained { complained = true; Journal.note("实时语音：收音格式转不了 \(buffer.format)") }
                return
            }
            //  没有回声消除时，它说话期间（外加一点余音）不收音，否则它会听见自己。
            //  戴耳机没有这个问题，可以一直收音、随时打断：defaults write app.xiaoyu.live headphones -bool true
            if !echoCancel && !UserDefaults.standard.bool(forKey: "headphones")
                && Date() < self.playingUntil.addingTimeInterval(0.3) { return }
            let capacity = AVAudioFrameCount(Double(buffer.frameLength) * 24000 / buffer.format.sampleRate) + 64
            guard let out = AVAudioPCMBuffer(pcmFormat: self.wire, frameCapacity: capacity) else { return }
            var fed = false
            var problem: NSError?
            converter.convert(to: out, error: &problem) { _, status in
                if fed { status.pointee = .noDataNow; return nil }
                fed = true
                status.pointee = .haveData
                return buffer
            }
            guard let samples = out.int16ChannelData, out.frameLength > 0 else {
                if !complained {
                    complained = true
                    Journal.note("实时语音：收音转不出声音（进 \(buffer.frameLength) 帧，出 \(out.frameLength) 帧）\(problem.map { "：" + $0.localizedDescription } ?? "")")
                }
                return
            }
            self.capture.withLock { $0.goodBuffers += 1 }
            var chunk = Data(bytes: samples[0], count: Int(out.frameLength) * 2)
            var energy: Float = 0
            for index in 0..<Int(out.frameLength) { let value = Float(samples[0][index]) / 32768; energy += value * value }
            let level = 10 * log10(max(energy / Float(out.frameLength), 1e-10))
            //  回声消除消不干净：它说话时麦克风里还剩一点它自己的声音（实测比底噪高几个分贝），
            //  对面可能把这点残余当成有人开口，自己把自己打断。它出声期间，只比底噪高一点的声音换成静音送出去；
            //  人说话比底噪高得多，照常送，所以仍然可以开口打断。
            //  关掉：defaults write app.xiaoyu.live echoGate -bool false
            let playing = Date() < self.playingUntil.addingTimeInterval(0.15)
            if !playing { noiseFloor = min(noiseFloor + 0.05, level) }
            if echoCancel, playing, level < noiseFloor + 9,
               (UserDefaults.standard.object(forKey: "echoGate") as? Bool) ?? true {
                chunk = Data(count: chunk.count)
            }
            let samplesToSend = chunk
            self.main(mine) {
                self.onLevel?(level)
                guard self.active, self.cloudUp else { return }
                self.peakLevel = max(self.peakLevel, level)
                self.sentChunks += 1
                let kind = self.duplex ? "session.input_audio.append" : "input_audio_buffer.append"
                self.send(["type": kind, "audio": samplesToSend.base64EncodedString()])
            }
        }
        tapBlock = tap
        input.installTap(onBus: 0, bufferSize: 2400, format: nil, block: tap)
        engine.prepare()
        guard generation == mine else { throw CancellationError() }
        try engine.start()
        guard generation == mine else { throw CancellationError() }
        player.volume = muted ? 0 : 1
        player.play()
    }

    private func receive(_ mine: Int, from task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            guard let self, self.generation == mine else { return }
            switch result {
            case .failure(let error):
                self.fail(L.t("语音连接断了：\(error.localizedDescription)", "The voice connection dropped: \(error.localizedDescription)"), mine)
            case .success(let message):
                if case .string(let text) = message, let data = text.data(using: .utf8),
                   let event = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                    self.handle(event, mine)
                }
                self.receive(mine, from: task)
            }
        }
    }

    private func fail(_ reason: String, _ mine: Int) {
        DispatchQueue.main.async {
            guard self.generation == mine else { return }
            self.stop()
            self.onClosed?(reason)
        }
    }

    private func main(_ mine: Int, _ work: @escaping () -> Void) {
        DispatchQueue.main.async { if self.generation == mine { work() } }
    }

    private func handle(_ event: [String: Any], _ mine: Int) {
        switch event["type"] as? String {
        case "session.started", "session.created":
            let started = event["type"] as? String == "session.started"
            main(mine) {
                guard self.duplex == started else { return }
                Journal.note(started ? "实时语音：会话开始" : "实时语音：会话建好")
                self.cloudUp = true
                self.checkReady()
            }
        case "session.input_transcript.delta":
            let piece = (event["delta"] as? String) ?? ""
            if !piece.isEmpty { main(mine) { self.duplexHeard(piece, mine) } }
        case "session.output_transcript.delta":
            let piece = (event["delta"] as? String) ?? ""
            if !piece.isEmpty { main(mine) { self.duplexSaid(piece, mine) } }
        case "session.delegation.created":
            guard let id = (event["delegation"] as? [String: Any])?["id"] as? String else { return }
            main(mine) { self.duplexDelegated(id, mine) }
        case "session.closed":
            let why = ((event["reason"] as? String) ?? (event["session"] as? [String: Any])?["status"] as? String) ?? ""
            Journal.note("实时语音：对面结束了会话 \(why)")
            fail(L.t("语音会话结束了。", "The voice session ended."), mine)
        case "response.output_audio.delta", "session.output_audio.delta":
            guard let encoded = event["delta"] as? String, let data = Data(base64Encoded: encoded), data.count >= 2 else { return }
            audio.async { [weak self] in
                guard let self, self.generation == mine, self.engine?.isRunning == true else { return }
                let frames = data.count / 2
                guard let buffer = AVAudioPCMBuffer(pcmFormat: self.playback, frameCapacity: AVAudioFrameCount(frames)),
                      let channel = buffer.floatChannelData else { return }
                buffer.frameLength = AVAudioFrameCount(frames)
                var peak: Float = 0
                data.withUnsafeBytes { raw in
                    let samples = raw.bindMemory(to: Int16.self)
                    for index in 0..<frames {
                        let value = Float(Int16(littleEndian: samples[index])) / 32768
                        channel[0][index] = value
                        peak = max(peak, abs(value))
                    }
                }
                self.player.scheduleBuffer(buffer, completionHandler: nil)
                //  全双工的模型不说话时也一直送静音过来；只有真有声音才算"它在说话"
                if peak > 0.004 { self.playingUntil = max(Date(), self.playingUntil).addingTimeInterval(Double(frames) / 24000) }
            }
        case "input_audio_buffer.speech_started":
            //  用户开口了：嘴里那半句立刻停
            audio.async { [weak self] in
                guard let self, self.generation == mine, self.engine?.isRunning == true else { return }
                self.player.stop()
                self.player.play()
                self.playingUntil = Date()
            }
            main(mine) { self.onSpeechStarted?() }
        case "conversation.item.input_audio_transcription.completed":
            let text = ((event["transcript"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !text.isEmpty { main(mine) { self.onUserText?(text) } }
        case "response.output_audio_transcript.done":
            let text = ((event["transcript"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if !text.isEmpty { main(mine) { self.onReply?(text) } }
        case "response.done":
            let response = (event["response"] as? [String: Any]) ?? [:]
            var calls: [Call] = []
            //  被打断、被取消的那一轮里的工具调用不算数
            if (response["status"] as? String) == "completed" {
                for item in (response["output"] as? [[String: Any]]) ?? [] where (item["type"] as? String) == "function_call" {
                    guard let id = item["call_id"] as? String, let name = item["name"] as? String else { continue }
                    let raw = ((item["arguments"] as? String) ?? "{}").data(using: .utf8) ?? Data()
                    let arguments = ((try? JSONSerialization.jsonObject(with: raw)) as? [String: Any]) ?? [:]
                    calls.append(Call(id: id, name: name, arguments: arguments))
                }
            }
            main(mine) { self.onTurn?(calls) }
        case "error":
            let detail = (event["error"] as? [String: Any]) ?? [:]
            Journal.note("实时语音报错：\((detail["code"] as? String) ?? "?") \((detail["message"] as? String) ?? "")")
        default:
            //  这套接口还新：没见过的事件记一下名字（只记名字，每种一次），排障时知道它发过什么
            if let kind = event["type"] as? String, !kind.hasSuffix(".appended"), kind != "session.usage.updated" {
                main(mine) { if self.duplex && self.oddEvents.insert(kind).inserted { Journal.note("实时语音：没处理的事件 \(kind)") } }
            }
        }
    }

    // MARK: 全双工方式：从听到的话里取要求

    private func duplexHeard(_ piece: String, _ mine: Int) {
        //  它已经答过的话不再算进下一句
        if answered { heardText = ""; shownHeard = ""; answered = false }
        if heardText.isEmpty { onSpeechStarted?() }
        heardText += piece
        heardAt = Date()
        //  「停」这种话不等它转交：字一出来就叫停。它转交往往要再等一两秒
        if Realtime.route("", heardText).name == "stop_work" { onStopWord?() }
        quietTimer?.invalidate()
        //  说完一阵它也没把事情交出来：这句只是闲聊。小羽要是被按住了，放开
        quietTimer = Timer.scheduledTimer(withTimeInterval: 2.5, repeats: false) { [weak self] _ in
            guard let self, self.generation == mine, self.delegationTimer == nil else { return }
            self.showHeard()
            //  它没把这句话交出来。小羽正干着活时，这句话多半就是说给这件事听的：交给上面去判断要不要当插话
            let text = self.heardText.trimmingCharacters(in: .whitespacesAndNewlines)
            if let take = self.onIgnored, take(text) { self.heardText = ""; self.shownHeard = "" }
            self.onTurn?([])
        }
    }

    private func showHeard() {
        let text = heardText.trimmingCharacters(in: .whitespacesAndNewlines)
        if !text.isEmpty && text != shownHeard { shownHeard = text; onUserText?(text) }
    }

    private func duplexSaid(_ piece: String, _ mine: Int) {
        //  用户还在说的时候它插的一两个字不算"答过了"，不然一句话会被切成两半
        if Date().timeIntervalSince(heardAt) > 1.0 { answered = true }
        saidText += piece
        saidTimer?.invalidate()
        saidTimer = Timer.scheduledTimer(withTimeInterval: 0.9, repeats: false) { [weak self] _ in
            guard let self, self.generation == mine else { return }
            let text = self.saidText.trimmingCharacters(in: .whitespacesAndNewlines)
            self.saidText = ""
            if !text.isEmpty { self.onReply?(text) }
        }
    }

    private func duplexDelegated(_ id: String, _ mine: Int) {
        //  交出来的通知往往比那句话的文字先到：等文字停了半秒再取，最多等一秒半
        let since = Date()
        delegationTimer?.invalidate()
        delegationTimer = Timer.scheduledTimer(withTimeInterval: 0.15, repeats: true) { [weak self] timer in
            guard let self, self.generation == mine else { timer.invalidate(); return }
            guard Date().timeIntervalSince(self.heardAt) > 0.5 || Date().timeIntervalSince(since) > 1.5 else { return }
            timer.invalidate()
            self.delegationTimer = nil
            self.quietTimer?.invalidate()
            self.showHeard()
            let text = self.heardText.trimmingCharacters(in: .whitespacesAndNewlines)
            self.heardText = ""; self.shownHeard = ""
            self.onTurn?([Realtime.route(id, text)])
        }
    }

    /// 一句话该走哪条路：叫停、只报了按键（不用看屏幕，直接按）、其余交给看屏幕的那个模型。
    static func route(_ id: String, _ text: String) -> Call {
        let bare = String(text.unicodeScalars.filter { !CharacterSet.punctuationCharacters.union(.whitespacesAndNewlines).union(.symbols).contains($0) }).lowercased()
        if ["停", "停下", "停下来", "停止", "停一下", "别做了", "不用做了", "不做了", "取消", "算了",
            "stop", "stopit", "stopthat", "stopnow", "cancel", "cancelit", "cancelthat", "nevermind", "forgetit", "abort"].contains(bare) {
            return Call(id: id, name: "stop_work", arguments: [:])
        }
        if let keys = spokenKeys(bare) { return Call(id: id, name: "press_keys", arguments: ["keys": keys]) }
        return Call(id: id, name: "operate", arguments: ["request": text])
    }

    /// 整句话只由按键名和连接词组成时，返回这串键；夹着别的字就不是。
    static func spokenKeys(_ bare: String) -> [String]? {
        let words: [(String, String?)] = [
            ("回车键", "return"), ("回车", "return"), ("确认键", "return"), ("空格键", "space"), ("空格", "space"),
            ("退格键", "delete"), ("退格", "delete"), ("删除键", "delete"), ("撤销", "cmd+z"), ("全选", "cmd+a"),
            ("selectall", "cmd+a"), ("backspace", "delete"), ("deletekey", "delete"), ("spacebar", "space"), ("escape", "escape"),
            ("return", "return"), ("enter", "return"), ("space", "space"), ("undo", "cmd+z"),
            ("please", nil), ("press", nil), ("arrow", nil), ("again", nil), ("then", nil), ("the", nil), ("and", nil), ("key", nil), ("hit", nil),
            ("left", "left"), ("right", "right"), ("down", "down"), ("up", "up"),
            ("tab", "tab"), ("esc", "escape"),
            ("方向键", nil), ("一下", nil), ("然后", nil), ("接着", nil), ("再按", nil), ("帮我", nil), ("向", nil), ("往", nil),
            ("按", nil), ("再", nil), ("请", nil), ("键", nil), ("和", nil),
            ("左", "left"), ("右", "right"), ("上", "up"), ("下", "down"),
        ]
        var rest = Substring(bare)
        var keys: [String] = []
        outer: while !rest.isEmpty {
            for (word, key) in words where rest.hasPrefix(word) {
                if let key { keys.append(key) }
                rest = rest.dropFirst(word.count)
                continue outer
            }
            return nil
        }
        return keys.isEmpty || keys.count > 30 ? nil : keys
    }
}

// MARK: - 说话

/// 把小羽的话念出来。用系统自带的语音合成：在本机完成，不经网络，也不需要额外授权。
/// 只念给人听的话（say 与最后的结果），不念命令。用户一按说话键就闭嘴——人开口时
/// 机器还在说，既听不清人，也会被麦克风录回去。
final class Voice: NSObject, AVSpeechSynthesizerDelegate {
    private let synthesizer = AVSpeechSynthesizer()
    private var queued = 0
    /// 排着队的话全念完了（被 hush 掐断不算）。连续对话靠它知道"我说完了，该你了"。
    var onQuiet: (() -> Void)?
    var speaking: Bool { queued > 0 }
    /// 实时语音开着时由模型自己出声，这边不念
    var muted = false

    override init() {
        super.init()
        synthesizer.delegate = self
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        queued = max(0, queued - 1)
        if queued == 0 { onQuiet?() }
    }

    func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        queued = max(0, queued - 1)
    }
    //  一段话最多念这么多字：长结果在卡片上看，全念出来要等很久
    private let limit = 160

    static var enabled: Bool {
        get { (UserDefaults.standard.object(forKey: "speak") as? Bool) ?? true }
        set { UserDefaults.standard.set(newValue, forKey: "speak") }
    }

    /// 念的声音跟着听写的语言走；可单独点名：`defaults write app.xiaoyu.live voice <语音标识>`
    private func voice() -> AVSpeechSynthesisVoice? {
        if let wanted = UserDefaults.standard.string(forKey: "voice"), !wanted.isEmpty,
           let chosen = AVSpeechSynthesisVoice(identifier: wanted) { return chosen }
        let language = Dictation.locale().identifier.replacingOccurrences(of: "_", with: "-")
        //  系统首选语言常带脚本码（zh-Hans-CN），语音只按 语言-地区 登记
        let parts = language.split(separator: "-")
        let short = parts.count >= 3 ? "\(parts[0])-\(parts[parts.count - 1])" : language
        return AVSpeechSynthesisVoice(language: short) ?? AVSpeechSynthesisVoice(language: String(parts.first ?? "zh"))
    }

    func speak(_ text: String) {
        guard Voice.enabled, !muted else { return }
        var clean = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty else { return }
        if clean.count > limit { clean = String(clean.prefix(limit)) + L.t("。后面的请看屏幕。", ". See the screen for the rest.") }
        let utterance = AVSpeechUtterance(string: clean)
        utterance.voice = voice()
        if let rate = UserDefaults.standard.object(forKey: "voiceRate") as? Double {
            utterance.rate = Float(max(0.1, min(1.0, rate)))
        }
        //  排队念：say 之后紧跟着结果，不该后一句把前一句掐断
        queued += 1
        synthesizer.speak(utterance)
    }

    func hush() {
        if synthesizer.isSpeaking { synthesizer.stopSpeaking(at: .immediate) }
    }
}

// MARK: - 卡片

/// 屏幕下方居中的一张浮窗。不成为 key window、不激活应用：前台应用始终是用户正在用的那个。
/// 能接键盘的浮窗：配合 nonactivatingPanel，字打在这里，前台应用仍是用户原来那个。
final class KeyPanel: NSPanel {
    override var canBecomeKey: Bool { true }
}

/// 小标上的音量波形：五根小竖条，跟着麦克风的音量起伏。
final class Meter: NSView {
    private var bars: [CALayer] = []
    private var history: [CGFloat] = [0, 0, 0, 0, 0]

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        for _ in 0..<5 {
            let bar = CALayer()
            bar.backgroundColor = NSColor.labelColor.cgColor
            bar.cornerRadius = 1.25
            layer?.addSublayer(bar)
            bars.append(bar)
        }
        draw()
    }

    required init?(coder: NSCoder) { fatalError() }
    override var intrinsicContentSize: NSSize { NSSize(width: 23, height: 16) }

    /// dBFS：-55 以下算静，-15 以上算满
    func push(_ level: Float) {
        let height = CGFloat(min(1, max(0, (level + 55) / 40)))
        history.removeFirst()
        history.append(height)
        draw()
    }

    func rest() {
        history = [0, 0, 0, 0, 0]
        draw()
    }

    private func draw() {
        CATransaction.begin()
        CATransaction.setAnimationDuration(0.08)
        for (index, bar) in bars.enumerated() {
            let tall = 3 + history[index] * 13
            bar.frame = CGRect(x: CGFloat(index) * 5, y: (16 - tall) / 2, width: 2.5, height: tall)
        }
        CATransaction.commit()
    }
}

final class Card: NSObject, NSTextFieldDelegate {
    private let panel: NSPanel
    private let input = NSTextField()
    private let stop = NSButton()
    private let keyboard = NSButton()
    private let meter = Meter(frame: .zero)
    /// 点了键盘按钮：想打字
    var onType: (() -> Void)?
    /// 小标上有没有键盘按钮（对话开着、可以改成打字的时候）
    var typable = false { didSet { keyboard.isHidden = !typable } }
    /// 小标上有没有音量波形
    var metering = false { didSet { meter.isHidden = !metering; if !metering { meter.rest() } } }
    private var countdown: Timer?
    private var placing = false
    /// 回车提交的文字（已去首尾空白，可能为空）
    var onSubmit: ((String) -> Void)?
    /// 输入框里出现了字
    var onTyping: (() -> Void)?
    /// 在输入框里按了 Esc
    var onCancel: (() -> Void)?
    /// 点了停止按钮
    var onStop: (() -> Void)?
    var stoppable = false { didSet { stop.isHidden = !stoppable } }
    /// 非空时，卡片到点不收起，而是缩回成一枚只写这几个字的小标（在听、当前任务名）
    var resting: String?
    private var widthLimit: NSLayoutConstraint!
    private var headerWidth: NSLayoutConstraint!
    private let pillWidth: CGFloat = 230
    private let title = NSTextField(labelWithString: "")
    private let body = NSTextField(wrappingLabelWithString: "")
    private let allow = NSButton(title: L.t("执行", "Go ahead"), target: nil, action: nil)
    private let deny = NSButton(title: L.t("取消", "Cancel"), target: nil, action: nil)
    private let buttons = NSStackView()
    private var hideTimer: Timer?
    var onAnswer: ((Bool) -> Void)?
    private let width: CGFloat = 460

    override init() {
        panel = KeyPanel(contentRect: NSRect(x: 0, y: 0, width: 460, height: 80),
                         styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: true)
        super.init()
        panel.level = .statusBar
        panel.isFloatingPanel = true
        panel.hidesOnDeactivate = false
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
        //  录屏与截图里不出现：模型看到自己的卡片会把它当成界面的一部分去点
        panel.sharingType = .none

        let backdrop = NSVisualEffectView()
        backdrop.material = .hudWindow
        backdrop.state = .active
        backdrop.blendingMode = .behindWindow
        backdrop.wantsLayer = true
        backdrop.layer?.cornerRadius = 14
        backdrop.layer?.masksToBounds = true

        title.font = .systemFont(ofSize: 11, weight: .semibold)
        title.textColor = .secondaryLabelColor
        body.font = .systemFont(ofSize: 14)
        body.textColor = .labelColor
        body.maximumNumberOfLines = 8
        //  长句子折行，超过八行才在末尾截断。原先整段只按一行截：一句长话（英文尤其）后半截就看不到了
        body.lineBreakMode = .byWordWrapping
        body.cell?.wraps = true
        body.cell?.truncatesLastVisibleLine = true
        body.preferredMaxLayoutWidth = width - 32
        allow.bezelStyle = .rounded
        allow.keyEquivalent = ""
        deny.bezelStyle = .rounded
        allow.target = self
        allow.action = #selector(tapAllow)
        deny.target = self
        deny.action = #selector(tapDeny)
        buttons.orientation = .horizontal
        buttons.spacing = 8
        buttons.addArrangedSubview(deny)
        buttons.addArrangedSubview(allow)
        buttons.isHidden = true

        stop.image = NSImage(systemSymbolName: "stop.circle.fill", accessibilityDescription: L.t("停止", "Stop"))?
            .withSymbolConfiguration(.init(pointSize: 20, weight: .regular))
        stop.isBordered = false
        stop.imagePosition = .imageOnly
        stop.contentTintColor = .labelColor
        stop.toolTip = L.t("停止", "Stop")
        stop.target = self
        stop.action = #selector(tapStop)
        stop.isHidden = true
        let spacer = NSView()
        spacer.setContentHuggingPriority(.defaultLow, for: .horizontal)
        keyboard.image = NSImage(systemSymbolName: "keyboard", accessibilityDescription: L.t("打字", "Type"))?
            .withSymbolConfiguration(.init(pointSize: 15, weight: .regular))
        keyboard.isBordered = false
        keyboard.imagePosition = .imageOnly
        keyboard.contentTintColor = .secondaryLabelColor
        keyboard.toolTip = L.t("改成打字", "Type instead")
        keyboard.target = self
        keyboard.action = #selector(tapKeyboard)
        keyboard.isHidden = true
        meter.isHidden = true
        let header = NSStackView(views: [meter, title, spacer, keyboard, stop])
        header.orientation = .horizontal
        header.alignment = .centerY
        header.spacing = 8
        //  可以拖到别处；位置记住，下次还在那里
        panel.isMovableByWindowBackground = true
        NotificationCenter.default.addObserver(self, selector: #selector(moved), name: NSWindow.didMoveNotification, object: panel)

        input.placeholderString = L.t("也可以直接打字，回车提交，Esc 取消", "Or just type: Return to send, Esc to cancel")
        input.font = .systemFont(ofSize: 14)
        input.bezelStyle = .roundedBezel
        input.focusRingType = .none
        input.delegate = self
        input.isHidden = true

        let stack = NSStackView(views: [header, body, input, buttons])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 6
        stack.edgeInsets = NSEdgeInsets(top: 12, left: 16, bottom: 12, right: 16)
        stack.translatesAutoresizingMaskIntoConstraints = false
        backdrop.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: backdrop.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: backdrop.trailingAnchor),
            stack.topAnchor.constraint(equalTo: backdrop.topAnchor),
            stack.bottomAnchor.constraint(equalTo: backdrop.bottomAnchor),
            input.widthAnchor.constraint(equalToConstant: width - 32),
        ])
        widthLimit = backdrop.widthAnchor.constraint(equalToConstant: width)
        headerWidth = header.widthAnchor.constraint(equalToConstant: width - 32)
        widthLimit.isActive = true
        headerWidth.isActive = true
        title.lineBreakMode = .byTruncatingTail
        title.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        panel.contentView = backdrop
    }

    @objc private func tapStop() { onStop?() }
    @objc private func tapKeyboard() { onType?() }

    func level(_ value: Float) { if metering { meter.push(value) } }

    /// 用户把它拖走了：记下顶边正中在哪。程序自己摆的不算。
    @objc private func moved() {
        guard !placing else { return }
        UserDefaults.standard.set(Double(panel.frame.midX), forKey: "cardX")
        UserDefaults.standard.set(Double(panel.frame.maxY), forKey: "cardTop")
    }

    /// 不上屏，把卡片现在的样子画成一张图。
    func snapshot(to url: URL) {
        guard let view = panel.contentView else { return }
        view.layoutSubtreeIfNeeded()
        guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return }
        view.cacheDisplay(in: view.bounds, to: bitmap)
        try? bitmap.representation(using: .png, properties: [:])?.write(to: url)
    }

    /// 回到屏幕顶部正中。
    func resetPlace() {
        UserDefaults.standard.removeObject(forKey: "cardX")
        UserDefaults.standard.removeObject(forKey: "cardTop")
        layout()
    }

    func controlTextDidChange(_ notification: Notification) {
        if !input.stringValue.isEmpty { onTyping?() }
    }

    func control(_ control: NSControl, textView: NSTextView, doCommandBy selector: Selector) -> Bool {
        if selector == #selector(NSResponder.insertNewline(_:)) { commit(); return true }
        if selector == #selector(NSResponder.cancelOperation(_:)) { onCancel?(); return true }
        return false
    }

    func commit() {
        onSubmit?(input.stringValue.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    /// 露出输入框并把键盘接过来。只在用户轻点说话键之后做：不声不响地抢键盘，
    /// 用户正往别的应用里打的字就落到这里来了。
    func beginInput() {
        input.stringValue = ""
        input.isHidden = false
        layout()
        panel.makeKeyAndOrderFront(nil)
        panel.makeFirstResponder(input)
    }

    /// 收起输入框，把键盘还给原来的应用。
    func endInput() {
        guard !input.isHidden else { return }
        input.isHidden = true
        input.stringValue = ""
        if panel.isKeyWindow {
            //  放下再摆回来：摆回来不带键盘焦点
            panel.orderOut(nil)
            panel.orderFrontRegardless()
        }
        layout()
    }

    /// 贴在屏幕顶部正中。只有标题时是一枚小标，有正文、按钮或输入框时展开。
    private func layout() {
        let pill = body.isHidden && input.isHidden && buttons.isHidden
        let wide = pill ? pillWidth : width
        widthLimit.constant = wide
        headerWidth.constant = wide - 32
        panel.contentView?.layoutSubtreeIfNeeded()
        let fitting = panel.contentView?.fittingSize ?? NSSize(width: wide, height: 40)
        let screen = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let height = max(pill ? 36 : 56, fitting.height)
        //  默认贴在顶部正中；被拖走过就以那时的顶边正中为准，展开收起都不跑位，也不出屏幕
        var centre = screen.midX
        var top = screen.maxY - 6
        if let x = UserDefaults.standard.object(forKey: "cardX") as? Double, let y = UserDefaults.standard.object(forKey: "cardTop") as? Double {
            let home = NSScreen.screens.first(where: { $0.frame.contains(CGPoint(x: x, y: y - 1)) })?.visibleFrame ?? screen
            centre = min(max(CGFloat(x), home.minX + wide / 2 + 4), home.maxX - wide / 2 - 4)
            top = min(max(CGFloat(y), home.minY + height + 4), home.maxY - 2)
        }
        placing = true
        panel.setFrame(NSRect(x: centre - wide / 2, y: top - height, width: wide, height: height), display: true)
        placing = false
    }

    /// 同意框还开着（按钮还在）。
    var asking: Bool { !buttons.isHidden }

    /// 后台说已经有回答了（用户开口答的）：把按钮收起来，不再回报。
    func settled() {
        panel.contentView?.layer?.borderWidth = 0
        countdown?.invalidate()
        countdown = nil
        allow.title = L.t("执行", "Go ahead")
        buttons.isHidden = true
    }

    @objc private func tapAllow() { answer(true) }
    @objc private func tapDeny() { answer(false) }

    private func answer(_ allowed: Bool) {
        countdown?.invalidate()
        countdown = nil
        allow.title = L.t("执行", "Go ahead")
        buttons.isHidden = true
        onAnswer?(allowed)
    }

    /// 显示一段文字。linger > 0 则过这么多秒自动收起；asking = 带「执行 / 取消」两个按钮；
    /// proceedAfter > 0 = 这么多秒里没人点取消就当同意（按钮上倒数给人看）。
    func show(_ heading: String, _ text: String, linger: TimeInterval = 0, asking: Bool = false, proceedAfter: Int = 0) {
        hideTimer?.invalidate()
        countdown?.invalidate()
        countdown = nil
        allow.title = L.t("执行", "Go ahead")
        if asking && proceedAfter > 0 {
            var left = proceedAfter
            allow.title = L.t("执行（\(left)）", "Go ahead (\(left))")
            countdown = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
                guard let self else { return }
                left -= 1
                if left <= 0 { self.answer(true) } else { self.allow.title = L.t("执行（\(left)）", "Go ahead (\(left))") }
            }
        }
        //  要用户表态的卡片换一副样子：橙色的边、盾牌、橙色标题。它是小羽在问你，不是你说的话的回显
        title.textColor = asking ? .systemOrange : .secondaryLabelColor
        title.font = .systemFont(ofSize: asking ? 12 : 11, weight: asking ? .bold : .semibold)
        if asking, let symbol = NSImage(systemSymbolName: "hand.tap.fill", accessibilityDescription: L.t("请你确认", "Please confirm"))?
            .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: 13, weight: .bold).applying(.init(paletteColors: [.systemOrange, .systemOrange]))) {
            //  标题前面一只点按的手：这一步要你点一下（或说一声）
            let mark = NSTextAttachment()
            mark.image = symbol
            mark.bounds = NSRect(x: 0, y: -2.5, width: symbol.size.width, height: symbol.size.height)
            let whole = NSMutableAttributedString(attachment: mark)
            whole.append(NSAttributedString(string: L.t("  小羽请你确认 · \(heading)", "  Xiaoyu needs your OK · \(heading)"), attributes: [
                .font: NSFont.systemFont(ofSize: 12, weight: .bold), .foregroundColor: NSColor.systemOrange]))
            title.attributedStringValue = whole
        } else {
            title.stringValue = asking ? L.t("小羽请你确认 · \(heading)", "Xiaoyu needs your OK · \(heading)") : heading
        }
        if let layer = panel.contentView?.layer {
            layer.borderWidth = asking ? 2 : 0
            layer.borderColor = NSColor.systemOrange.cgColor
            layer.cornerRadius = 14
        }
        if asking {
            //  第一行是问的那句话，大一号；后面是缘由，小一号、灰一些。上下各留出空来，不挤成一坨
            let lines = text.split(separator: "\n", omittingEmptySubsequences: true).map(String.init)
            let style = NSMutableParagraphStyle()
            style.paragraphSpacing = 6
            style.lineSpacing = 2
            let whole = NSMutableAttributedString(string: lines.first ?? text, attributes: [
                .font: NSFont.systemFont(ofSize: 16, weight: .semibold), .foregroundColor: NSColor.labelColor, .paragraphStyle: style])
            for line in lines.dropFirst() {
                whole.append(NSAttributedString(string: "\n" + line, attributes: [
                    .font: NSFont.systemFont(ofSize: 12.5), .foregroundColor: NSColor.secondaryLabelColor, .paragraphStyle: style]))
            }
            body.attributedStringValue = whole
        } else {
            body.font = .systemFont(ofSize: 14)
            body.textColor = .labelColor
            body.stringValue = text
        }
        (body.superview as? NSStackView)?.setCustomSpacing(asking ? 14 : 6, after: body)
        if let header = (body.superview as? NSStackView)?.arrangedSubviews.first {
            (body.superview as? NSStackView)?.setCustomSpacing(asking ? 12 : 6, after: header)
        }
        body.isHidden = text.isEmpty
        buttons.isHidden = !asking
        layout()
        panel.orderFrontRegardless()
        if linger > 0 {
            hideTimer = Timer.scheduledTimer(withTimeInterval: linger, repeats: false) { [weak self] _ in self?.hide() }
        }
    }

    func hide() {
        hideTimer?.invalidate()
        input.isHidden = true
        if let resting {
            //  还在对话或还在干活：缩回小标，不消失
            title.stringValue = resting
            body.isHidden = true
            buttons.isHidden = true
            layout()
            panel.orderFrontRegardless()
            return
        }
        panel.orderOut(nil)
    }
}

// MARK: - 屏幕上的那一层

/// 铺满一块屏幕的透明层：小羽自己的光标、屏幕上的字幕、圈出来的位置都画在这里。
/// 不接鼠标（点得穿）、不出现在截图和录屏里（不然模型会看见自己的光标和字，当成界面的一部分）。
/// 系统的鼠标指针一直是用户的，这一层从不去动它。
final class Stage {
    private let window: NSWindow
    private let root = CALayer()
    private let cursor = CALayer()
    private let captionBox = CALayer()
    private let captionText = CATextLayer()
    private var marks: [CALayer] = []
    private var cursorTimer: Timer?
    private var captionTimer: Timer?
    private var markTimer: Timer?
    private var cursorShown = false
    /// 水纹、圈和标签的颜色：取光标渐变中段的蓝紫
    private let tint = NSColor(srgbRed: 0.29, green: 0.33, blue: 0.96, alpha: 1)

    init() {
        window = NSWindow(contentRect: NSScreen.main?.frame ?? NSRect(x: 0, y: 0, width: 1440, height: 900),
                          styleMask: [.borderless], backing: .buffered, defer: true)
        window.isOpaque = false
        window.backgroundColor = .clear
        window.hasShadow = false
        window.ignoresMouseEvents = true
        window.level = NSWindow.Level(rawValue: NSWindow.Level.statusBar.rawValue - 1)
        window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        window.sharingType = .none
        window.isReleasedWhenClosed = false
        let view = NSView()
        view.wantsLayer = true
        view.layer = root
        window.contentView = view

        //  光标：一枚圆润的箭头，蓝到紫的渐变描边、白色的芯，尖端朝左上，尖端就是落点。
        //  形状是两条路径（外形与白芯），坐标照原图的画布，这里缩到 30 点高
        let outer = Stage.arrowOuter
        let inner = Stage.arrowInner
        //  外形在原画布里占 x 467…917、y 478…980；白芯占 x 497…871、y 516…890
        let scale: CGFloat = 30.0 / 502.0
        let size = CGSize(width: 450 * scale, height: 502 * scale)
        func colour(_ hex: UInt32) -> CGColor {
            NSColor(srgbRed: CGFloat((hex >> 16) & 0xff) / 255, green: CGFloat((hex >> 8) & 0xff) / 255, blue: CGFloat(hex & 0xff) / 255, alpha: 1).cgColor
        }
        func masked(_ d: String, minX: CGFloat, maxY: CGFloat, width: CGFloat, height: CGFloat, colours: [CGColor], stops: [NSNumber], end: CGPoint) -> CAGradientLayer {
            let gradient = CAGradientLayer()
            gradient.frame = CGRect(x: (minX - 467) * scale, y: (980 - maxY) * scale, width: width * scale, height: height * scale)
            gradient.colors = colours
            gradient.locations = stops
            //  原图的坐标 y 朝下，这里 y 朝上：起点在左上
            gradient.startPoint = CGPoint(x: 0, y: 1)
            gradient.endPoint = end
            let mask = CAShapeLayer()
            mask.path = Stage.path(d) { CGPoint(x: ($0 - minX) * scale, y: (maxY - $1) * scale) }
            gradient.mask = mask
            return gradient
        }
        cursor.bounds = CGRect(origin: .zero, size: size)
        cursor.addSublayer(masked(outer, minX: 467, maxY: 980, width: 450, height: 502,
                                  colours: [colour(0x00b9f5), colour(0x1555f5), colour(0x793bf1), colour(0xed65ef)],
                                  stops: [0, 0.42, 0.75, 1], end: CGPoint(x: 1, y: 0.15)))
        cursor.addSublayer(masked(inner, minX: 497, maxY: 890, width: 374, height: 374,
                                  colours: [colour(0xffffff), colour(0xffffff), colour(0xe9d8fb)],
                                  stops: [0, 0.75, 1], end: CGPoint(x: 0.9, y: 0)))
        //  锚点放在箭头尖上（原画布约 480,492）：position 就是落点
        cursor.anchorPoint = CGPoint(x: (480 - 467) / 450.0, y: (980 - 492) / 502.0)
        cursor.shadowColor = NSColor.black.cgColor
        cursor.shadowOpacity = 0.3
        cursor.shadowRadius = 3
        cursor.shadowOffset = CGSize(width: 0, height: -1)
        cursor.opacity = 0
        root.addSublayer(cursor)

        captionBox.backgroundColor = NSColor.black.withAlphaComponent(0.62).cgColor
        captionBox.cornerRadius = 16
        captionBox.opacity = 0
        captionText.alignmentMode = .center
        captionText.isWrapped = true
        captionText.truncationMode = .end
        captionText.foregroundColor = NSColor.white.cgColor
        captionText.contentsScale = NSScreen.main?.backingScaleFactor ?? 2
        captionBox.addSublayer(captionText)
        root.addSublayer(captionBox)
    }

    /// 箭头的两条路径（外形与白芯），坐标照原图的画布：光标和菜单栏图标都用它
    static let arrowOuter = "M 476,541 C 467,498 495,478 532,493 C 642,538 785,616 873,686 C 917,721 900,766 852,775 L 785,785 Q 766,787 776,804 C 802,848 846,907 844,935 C 842,971 810,980 779,958 C 740,931 696,887 668,861 Q 658,851 650,864 C 620,907 600,945 572,944 C 546,944 534,919 526,887 Z"
    static let arrowInner = "M 503,566 C 497,532 518,516 548,528 C 648,568 779,637 839,687 C 871,713 861,735 824,737 L 715,738 C 679,738 667,749 649,780 L 602,861 C 584,890 569,882 560,850 Z"

    /// 菜单栏用的单色箭头：外形挖掉白芯，只剩一圈轮廓和那条尾巴。
    static func menuBarIcon() -> NSImage {
        let side: CGFloat = 18
        let image = NSImage(size: NSSize(width: side, height: side), flipped: false) { _ in
            //  外形在原画布里占 x 467…917、y 478…980；缩到 15.5 点高，摆在正中
            let scale: CGFloat = 15.5 / 502.0
            let dx = (side - 450 * scale) / 2, dy = (side - 502 * scale) / 2
            let map: (CGFloat, CGFloat) -> CGPoint = { CGPoint(x: dx + ($0 - 467) * scale, y: dy + (980 - $1) * scale) }
            guard let context = NSGraphicsContext.current?.cgContext else { return false }
            context.addPath(Stage.path(Stage.arrowOuter, map: map))
            context.addPath(Stage.path(Stage.arrowInner, map: map))
            context.setFillColor(NSColor.black.cgColor)
            context.fillPath(using: .evenOdd)
            return true
        }
        image.isTemplate = true
        return image
    }

    /// 把一段只含 M / L / C / Q / Z（绝对坐标）的路径描述变成路径；map 把原画布的点换到图层里。
    static func path(_ d: String, map: (CGFloat, CGFloat) -> CGPoint) -> CGPath {
        let path = CGMutablePath()
        var numbers: [CGFloat] = []
        var command: Character = "M"
        func flush() {
            let points = stride(from: 0, to: numbers.count - 1, by: 2).map { map(numbers[$0], numbers[$0 + 1]) }
            switch command {
            case "M": if let first = points.first { path.move(to: first) }
            case "L": points.forEach { path.addLine(to: $0) }
            case "C": for index in stride(from: 0, to: points.count - 2, by: 3) { path.addCurve(to: points[index + 2], control1: points[index], control2: points[index + 1]) }
            case "Q": for index in stride(from: 0, to: points.count - 1, by: 2) { path.addQuadCurve(to: points[index + 1], control: points[index]) }
            case "Z": path.closeSubpath()
            default: break
            }
            numbers = []
        }
        for token in d.replacingOccurrences(of: ",", with: " ").split(separator: " ") {
            if let value = Double(token) { numbers.append(CGFloat(value)) }
            else if let letter = token.first { flush(); command = letter }
        }
        flush()
        return path
    }

    /// 左上角为原点的屏幕坐标 → 这一层里的坐标。顺带把这一层挪到那个点所在的屏幕上。
    private func place(_ x: Double, _ y: Double) -> CGPoint {
        let top = NSScreen.screens.first?.frame.maxY ?? 900
        let global = CGPoint(x: x, y: Double(top) - y)
        let screen = NSScreen.screens.first(where: { $0.frame.contains(global) }) ?? NSScreen.main ?? NSScreen.screens[0]
        if window.frame != screen.frame {
            window.setFrame(screen.frame, display: false)
            cursorShown = false
        }
        return CGPoint(x: global.x - screen.frame.minX, y: global.y - screen.frame.minY)
    }

    private func front() {
        if !window.isVisible { window.orderFrontRegardless() }
    }

    /// 光标滑到这一点，到了之后点一圈水纹。speed 是快慢的倍数（1 是默认，越大越快）。
    func point(_ x: Double, _ y: Double) {
        let target = place(x, y)
        front()
        let speed = min(4, max(0.25, (UserDefaults.standard.object(forKey: "pointerSpeed") as? Double) ?? 1))
        let glide = 0.22 / speed
        cursorTimer?.invalidate()
        if !cursorShown {
            //  第一次出现：从屏幕顶部正中（小标那里）出来，不凭空冒在目标上
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            cursor.position = CGPoint(x: root.bounds.midX, y: root.bounds.maxY - 40)
            CATransaction.commit()
            cursorShown = true
        }
        CATransaction.begin()
        CATransaction.setAnimationDuration(glide)
        CATransaction.setAnimationTimingFunction(CAMediaTimingFunction(name: .easeInEaseOut))
        cursor.position = target
        cursor.opacity = 1
        CATransaction.commit()
        DispatchQueue.main.asyncAfter(deadline: .now() + glide) { [weak self] in self?.ripple(target) }
        //  一阵子没有新动作就淡掉
        cursorTimer = Timer.scheduledTimer(withTimeInterval: 6, repeats: false) { [weak self] _ in self?.hideCursor() }
    }

    /// 语音对话开着时光标一直留在屏幕上：用户要知道她现在在哪。闲着时只是变淡，不消失。
    var pinned = false {
        didSet {
            guard pinned != oldValue else { return }
            if pinned {
                //  刚接通还没动过：先停在系统鼠标所在的地方
                if !cursorShown {
                    let mouse = NSEvent.mouseLocation, top = NSScreen.screens.first?.frame.maxY ?? 900
                    point(Double(mouse.x), Double(top - mouse.y))
                }
            } else {
                hideCursor()
            }
        }
    }

    func hideCursor() {
        cursorTimer?.invalidate()
        if pinned {
            cursor.opacity = 0.55
            return
        }
        cursor.opacity = 0
        cursorShown = false
    }

    /// 滚动：光标朝滚动的方向晃两下，看得出她在翻。
    func nudge(_ direction: String) {
        guard cursorShown else { return }
        cursor.opacity = 1
        let reach: CGFloat = 26
        let offset: CGSize = ["up": CGSize(width: 0, height: reach), "down": CGSize(width: 0, height: -reach),
                              "left": CGSize(width: -reach, height: 0), "right": CGSize(width: reach, height: 0)][direction] ?? CGSize(width: 0, height: -reach)
        let bob = CAKeyframeAnimation(keyPath: "position")
        bob.isAdditive = true
        bob.values = [CGPoint.zero, CGPoint(x: offset.width, y: offset.height), CGPoint.zero,
                      CGPoint(x: offset.width * 0.6, y: offset.height * 0.6), CGPoint.zero].map { NSValue(point: $0) }
        bob.keyTimes = [0, 0.3, 0.55, 0.8, 1]
        bob.duration = 0.55
        bob.beginTime = CACurrentMediaTime() + 0.2
        cursor.add(bob, forKey: "nudge")
        linger()
    }

    /// 按键、打字：光标原地点一圈水纹。
    func pulse() {
        guard cursorShown else { return }
        cursor.opacity = 1
        let at = cursor.position
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { [weak self] in self?.ripple(self?.cursor.position ?? at) }
        linger()
    }

    private func linger() {
        cursorTimer?.invalidate()
        cursorTimer = Timer.scheduledTimer(withTimeInterval: 6, repeats: false) { [weak self] _ in self?.hideCursor() }
    }

    private func ripple(_ at: CGPoint) {
        let ring = CAShapeLayer()
        ring.path = CGPath(ellipseIn: CGRect(x: -14, y: -14, width: 28, height: 28), transform: nil)
        ring.fillColor = nil
        ring.strokeColor = tint.cgColor
        ring.lineWidth = 2.5
        ring.position = at
        ring.opacity = 0
        root.insertSublayer(ring, below: cursor)
        let grow = CABasicAnimation(keyPath: "transform.scale")
        grow.fromValue = 0.3
        grow.toValue = 1.5
        let fade = CABasicAnimation(keyPath: "opacity")
        fade.fromValue = 0.9
        fade.toValue = 0
        let both = CAAnimationGroup()
        both.animations = [grow, fade]
        both.duration = 0.45
        ring.add(both, forKey: nil)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { ring.removeFromSuperlayer() }
    }

    /// 屏幕中下方的一行大字：小羽说的话。过几秒自己消失。
    func caption(_ text: String, seconds: TimeInterval? = nil) {
        let shown = String(text.prefix(160))
        guard !shown.isEmpty else { return }
        if window.frame != (NSScreen.main?.frame ?? window.frame) && !cursorShown, let main = NSScreen.main {
            window.setFrame(main.frame, display: false)
        }
        front()
        let size: CGFloat = shown.count <= 14 ? 44 : (shown.count <= 40 ? 30 : 22)
        let font = NSFont.systemFont(ofSize: size, weight: .semibold)
        let limit = min(root.bounds.width - 160, 980)
        let needed = (shown as NSString).boundingRect(with: NSSize(width: limit, height: 600),
                                                      options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: [.font: font])
        let box = CGSize(width: ceil(needed.width) + 56, height: ceil(needed.height) + 34)
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        captionText.font = font
        captionText.fontSize = size
        captionText.string = shown
        captionBox.bounds = CGRect(origin: .zero, size: box)
        captionBox.position = CGPoint(x: root.bounds.midX, y: root.bounds.height * 0.24)
        captionText.frame = CGRect(x: 28, y: 15, width: box.width - 56, height: box.height - 30)
        CATransaction.commit()
        captionBox.opacity = 1
        captionTimer?.invalidate()
        let stay = seconds ?? min(9, 2.2 + Double(shown.count) * 0.12)
        captionTimer = Timer.scheduledTimer(withTimeInterval: stay, repeats: false) { [weak self] _ in self?.captionBox.opacity = 0 }
    }

    func hideCaption() {
        captionTimer?.invalidate()
        captionBox.opacity = 0
    }

    /// 把一个位置圈出来给人看，可带几个字。圈一阵子自己消失；连着圈几个会并排留着。
    func mark(_ x: Double, _ y: Double, _ text: String) {
        let at = place(x, y)
        front()
        let group = CALayer()
        group.position = at
        let ring = CAShapeLayer()
        ring.path = CGPath(ellipseIn: CGRect(x: -24, y: -24, width: 48, height: 48), transform: nil)
        ring.fillColor = tint.withAlphaComponent(0.12).cgColor
        ring.strokeColor = tint.cgColor
        ring.lineWidth = 3
        group.addSublayer(ring)
        let pulse = CABasicAnimation(keyPath: "transform.scale")
        pulse.fromValue = 1.0
        pulse.toValue = 1.18
        pulse.duration = 0.7
        pulse.autoreverses = true
        pulse.repeatCount = .infinity
        ring.add(pulse, forKey: nil)
        if !text.isEmpty {
            let font = NSFont.systemFont(ofSize: 14, weight: .semibold)
            let width = ceil((text as NSString).size(withAttributes: [.font: font]).width) + 20
            let tag = CALayer()
            tag.backgroundColor = tint.cgColor
            tag.cornerRadius = 9
            //  标签放在圈的右边；靠近屏幕右缘就放左边
            let right = at.x + 34 + width < root.bounds.width - 8
            tag.frame = CGRect(x: right ? 32 : -32 - width, y: -13, width: width, height: 26)
            let label = CATextLayer()
            label.string = text
            label.font = font
            label.fontSize = 14
            label.foregroundColor = NSColor.white.cgColor
            label.alignmentMode = .center
            label.contentsScale = NSScreen.main?.backingScaleFactor ?? 2
            label.frame = CGRect(x: 0, y: 3, width: width, height: 19)
            tag.addSublayer(label)
            group.addSublayer(tag)
        }
        root.addSublayer(group)
        marks.append(group)
        markTimer?.invalidate()
        markTimer = Timer.scheduledTimer(withTimeInterval: 12, repeats: false) { [weak self] _ in self?.clearMarks() }
    }

    /// 不上屏，把这一层现在的样子画成一张图（垫一块灰底）。看样子、排版用。
    func snapshot(to url: URL) {
        let size = window.frame.size
        root.frame = CGRect(origin: .zero, size: size)
        guard let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size.width), pixelsHigh: Int(size.height),
                                            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
              let context = NSGraphicsContext(bitmapImageRep: bitmap) else { return }
        context.cgContext.setFillColor(NSColor(white: 0.55, alpha: 1).cgColor)
        context.cgContext.fill(CGRect(origin: .zero, size: size))
        root.render(in: context.cgContext)
        try? bitmap.representation(using: .png, properties: [:])?.write(to: url)
    }

    private func tag(_ text: String) -> CALayer {
        let font = NSFont.systemFont(ofSize: 14, weight: .semibold)
        let width = ceil((text as NSString).size(withAttributes: [.font: font]).width) + 20
        let tag = CALayer()
        tag.backgroundColor = tint.cgColor
        tag.cornerRadius = 9
        tag.bounds = CGRect(x: 0, y: 0, width: width, height: 26)
        let label = CATextLayer()
        label.string = text
        label.font = font
        label.fontSize = 14
        label.foregroundColor = NSColor.white.cgColor
        label.alignmentMode = .center
        label.contentsScale = NSScreen.main?.backingScaleFactor ?? 2
        label.frame = CGRect(x: 0, y: 3, width: width, height: 19)
        tag.addSublayer(label)
        return tag
    }

    /// 框出一块区域（box：两个对角）或画一个箭头（arrow：从第一个点指向第二个）。和圈一样，过一会儿自己消失。
    func draw(_ shape: String, _ x1: Double, _ y1: Double, _ x2: Double, _ y2: Double, _ text: String) {
        let a = place(x1, y1), b = place(x2, y2)
        front()
        let group = CALayer()
        let line = CAShapeLayer()
        line.strokeColor = tint.cgColor
        line.lineWidth = 3
        line.lineCap = .round
        line.lineJoin = .round
        var anchor = a
        if shape == "box" {
            let rect = CGRect(x: min(a.x, b.x), y: min(a.y, b.y), width: abs(a.x - b.x), height: abs(a.y - b.y)).insetBy(dx: -4, dy: -4)
            line.path = CGPath(roundedRect: rect, cornerWidth: 8, cornerHeight: 8, transform: nil)
            line.fillColor = tint.withAlphaComponent(0.08).cgColor
            //  标签贴在框的左上角外面；顶到屏幕上缘就放进框里
            anchor = CGPoint(x: rect.minX, y: rect.maxY + 17 < root.bounds.height - 4 ? rect.maxY + 17 : rect.maxY - 17)
        } else {
            let path = CGMutablePath()
            path.move(to: a)
            path.addLine(to: b)
            let angle = atan2(b.y - a.y, b.x - a.x)
            for side in [CGFloat.pi * 0.84, -CGFloat.pi * 0.84] {
                path.move(to: b)
                path.addLine(to: CGPoint(x: b.x + cos(angle + side) * 16, y: b.y + sin(angle + side) * 16))
            }
            line.path = path
            line.fillColor = nil
            anchor = CGPoint(x: a.x, y: a.y + (b.y > a.y ? -20 : 20))
        }
        group.addSublayer(line)
        if !text.isEmpty {
            let label = tag(text)
            let half = label.bounds.width / 2
            //  标签的左缘对齐锚点，出了屏幕就往回收
            let x = min(max(anchor.x + half, half + 6), root.bounds.width - half - 6)
            label.position = CGPoint(x: x, y: min(max(anchor.y, 17), root.bounds.height - 17))
            group.addSublayer(label)
        }
        root.addSublayer(group)
        marks.append(group)
        markTimer?.invalidate()
        markTimer = Timer.scheduledTimer(withTimeInterval: 12, repeats: false) { [weak self] _ in self?.clearMarks() }
    }

    func clearMarks() {
        markTimer?.invalidate()
        marks.forEach { $0.removeFromSuperlayer() }
        marks = []
    }
}

// MARK: - 应用

final class AppDelegate: NSObject, NSApplicationDelegate {
    private let talkID: UInt32 = 1
    private let escapeID: UInt32 = 2
    private let link: Link
    private let card = Card()
    private let stage = Stage()
    private let backend = Backend()
    private let badge = WatchBadge()
    private var watchReady = false
    private let wake = Wake()
    private let wakeEscapeID: UInt32 = 7
    private var wakePressedAt = Date()
    private var readyTimeout: Timer?
    private let greeter = Greeter()
    private var greetItem: NSMenuItem?
    private var holdWatch: Timer?
    private var toleranceItem: NSMenuItem?
    private var watchItem: NSMenuItem?
    private var backendItem: NSMenuItem?
    private var actItem: NSMenuItem?
    private var loginItem: NSMenuItem?
    private var reviewItem: NSMenuItem?
    private var usageItem: NSMenuItem?
    private var voiceSince: Date?
    /// 对话开着时改成了打字
    private var voiceTyping = false
    private let dictation = Dictation()
    private let recorder = Recorder()
    private let realtime = Realtime()
    //  非空 = 用实时语音模型对话（由小羽那一侧决定，ready 消息里带来）
    private var realtimeModel = ""
    private var connectingVoice = false
    //  模型调用 operate 后等着结果的那一次调用
    private var pendingCall: String?
    //  正在做的那件事的名字，显示在小标上
    private var taskTitle = ""
    private var lastVoice = Date()
    private var idleTimer: Timer?
    //  实时语音开着但这么久没人说话、也没在干活，就关掉：麦克风不该无限期地开着往外送
    private let idleSeconds = 90.0
    //  声音交给云端识别（由小羽那一侧决定，ready 消息里带来）；否则用系统的听写
    private var cloud = false
    private var cloudName = ""
    private var loudest: Float = -100
    private var levelTick = 0
    //  音量高过这个（dBFS）算有人在说话
    private var voiceLevel: Float { Float((UserDefaults.standard.object(forKey: "voiceLevel") as? Double) ?? -40) }
    private let voice = Voice()
    private var speakItem: NSMenuItem?
    private var started = false
    /// 独立安装版：密钥确认配过了（只在本次运行里记，下次启动再查一遍，很快）
    private var keyReady = false
    private var checkingKey = false
    private var talk = Shortcut.configured().0
    //  免按住：轻点一下说话键开始听，停顿够久自动交出去
    private var handsFree = false
    private var wantsFollowUp = false
    //  正在输入框里打字（听写已停）
    private var composing = false
    //  小羽干着活时开的口：这句话是插话，开口时已让它先停手等着
    private var steering = false
    private var pressedAt = Date.distantPast
    private var listenStarted = Date.distantPast
    private var lastHeard = Date.distantPast
    private var heardSomething = false
    private var endpointTimer: Timer?
    private var continueItem: NSMenuItem?
    //  一句话说完后要安静这么久才算说完；想事情时的停顿比这短
    private var pauseSeconds: Double { max(0.6, min(5, (UserDefaults.standard.object(forKey: "pauseSeconds") as? Double) ?? 1.4)) }
    //  开始听之后这么久一个字没有，就不等了
    private let silenceSeconds = 7.0
    //  按下不到这么久就松开算"轻点"，否则算"按住说话"
    private let tapSeconds = 0.35
    static var continuous: Bool {
        get { (UserDefaults.standard.object(forKey: "continuous") as? Bool) ?? false }
        set { UserDefaults.standard.set(newValue, forKey: "continuous") }
    }
    private var statusItem: NSStatusItem?
    private var connected = false
    private var busy = false
    private var listening = false
    private var targetApp = ""
    private var lastEscape = Date.distantPast
    private var saidSoFar: [String] = []

    override init() {
        let directory = NSHomeDirectory() + "/Library/Application Support/xiaoyu/live"
        link = Link(path: directory + "/ipc.sock")
        super.init()
    }

    //  系统的钥匙串和「密码」：小羽不看、不碰。它们到了前台就自动关掉监控；用户这时叫她做事，她唯一能对它们做的
    //  是把它们收起来（隐藏到后台）。名单与电脑操作辅助进程里的一致
    static let vaults: Set<String> = ["com.apple.passwords", "com.apple.keychainaccess"]
    static func isVault(_ app: NSRunningApplication?) -> Bool {
        vaults.contains((app?.bundleIdentifier ?? "").lowercased())
    }

    /// 钥匙串在最前面就把它收起来。返回是否收了。
    @discardableResult
    private func tuckVault() -> Bool {
        guard let front = NSWorkspace.shared.frontmostApplication, AppDelegate.isVault(front) else { return false }
        let name = front.localizedName ?? L.t("钥匙串", "Keychain")
        front.hide()
        Journal.note("钥匙串在前台：收到后台")
        card.show(L.t("已把「\(name)」收到后台", "Moved \(name) to the background"), L.t("小羽不看、不操作它。", "Xiaoyu doesn't look at it or operate it."), linger: 6)
        return true
    }

    @objc private func appActivated(_ note: Notification) {
        let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
        guard AppDelegate.isVault(app), WatchBadge.on else { return }
        let name = app?.localizedName ?? L.t("钥匙串", "Keychain")
        Journal.note("钥匙串到了前台：自动关闭监控")
        setWatch(false, saying: L.t("你打开了\(name)，我把监控关掉了，不看屏幕。用完后说「打开监控」就恢复。", "You opened \(name), so I turned monitoring off and I'm not looking at the screen. Say \"turn on monitoring\" when you're done."), lasting: false)
        card.show(L.t("监控已自动关闭", "Monitoring turned off automatically"), L.t("你打开了「\(name)」。小羽不看它，也不操作它。\n用完后说「打开监控」恢复。", "You opened \(name). Xiaoyu doesn't look at it or operate it.\nSay \"turn on monitoring\" when you're done."), linger: 10)
    }

    private func demoWake(at: Int) {
        //  离线演示，不连后台。默认不开麦克风，明确带 --selftest-audio 才测真机启动延迟。
        let testAudio = CommandLine.arguments.contains("--selftest-audio")
        //  给人看效果、量时间用；这时它会出现在录屏里
        let after = at + 1 < CommandLine.arguments.count ? (Double(CommandLine.arguments[at + 1]) ?? 4) : 4
        let cancel = CommandLine.arguments.contains("cancel")
        wake.capturable = true
        var sound: AVAudioPlayer?
        wake.onAwake = { if let url = Wake.readySound { sound = try? AVAudioPlayer(contentsOf: url); sound?.play() } }
        wake.onFinished = { [weak self] in
            if testAudio, let self {
                Journal.note("唤醒自检：收音回调共 \(self.realtime.checkedBuffers) 次")
                self.realtime.stop()
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { _ = sound; NSApp.terminate(nil) }
        }
        wake.onBroken = { NSApp.terminate(nil) }
        let pressed = Date()
        guard wake.begin(pressedAt: pressed, muted: false, label: "⌥Space") else {
            print("放不了：素材不在、关掉了，或系统开着减少动态效果")
            NSApp.terminate(nil)
            return
        }
        var devicesReady = !testAudio
        var timerFired = false
        if testAudio {
            realtime.onAudioUp = { [weak self] in
                devicesReady = true
                Journal.note("唤醒自检：麦克风已起（按键后 \(Int(Date().timeIntervalSince(pressed) * 1000)) 毫秒）")
                if timerFired && !cancel { self?.wake.ready() }
            }
            realtime.onClosed = { reason in
                Journal.note("唤醒自检：\(reason)")
                NSApp.terminate(nil)
            }
            realtime.checkDevicesForDemo()
        }
        // 演示不留常驻窗口，即使设备或片段交接出错也要退出。
        DispatchQueue.main.asyncAfter(deadline: .now() + max(15, after + 7)) { NSApp.terminate(nil) }
        DispatchQueue.main.asyncAfter(deadline: .now() + after) { [weak self] in
            guard let self else { return }
            timerFired = true
            if cancel {
                if testAudio { self.realtime.stop() }
                self.wake.finish(animated: true)
                DispatchQueue.main.asyncAfter(deadline: .now() + 1) { NSApp.terminate(nil) }
            } else if devicesReady {
                self.wake.ready()
            }
        }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(appActivated(_:)),
                                                          name: NSWorkspace.didActivateApplicationNotification, object: nil)
        //  平时只在菜单栏，不占程序坞。想在程序坞里看到它（比如看图标）：
        //  启动时加 --dock，或 defaults write app.xiaoyu.live showInDock -bool true
        if CommandLine.arguments.contains("--dock") || UserDefaults.standard.bool(forKey: "showInDock") {
            NSApp.setActivationPolicy(.regular)
        }
        if let at = CommandLine.arguments.firstIndex(of: "--route"), at + 1 < CommandLine.arguments.count {
            //  只看一句话会被分到哪条路，不联网、不动手：给测试和排障用
            let call = Realtime.route("x", CommandLine.arguments[at + 1])
            print(call.name, (call.arguments["keys"] as? [String])?.joined(separator: " ") ?? (call.arguments["request"] as? String) ?? "")
            exit(0)
        }
        if let at = CommandLine.arguments.firstIndex(of: "--render-watch"), at + 1 < CommandLine.arguments.count {
            WatchBadge.render(to: URL(fileURLWithPath: CommandLine.arguments[at + 1], isDirectory: true))
            exit(0)
        }
        if let at = CommandLine.arguments.firstIndex(of: "--render"), at + 1 < CommandLine.arguments.count {
            //  不上屏、不连小羽：把屏幕上那一层和卡片的几种样子画成图片存到这个目录
            let out = URL(fileURLWithPath: CommandLine.arguments[at + 1], isDirectory: true)
            let stage = Stage()
            stage.point(420, 300)
            stage.mark(760, 520, "点这里")
            stage.mark(980, 240, "")
            WatchBadge.render(to: out)
            stage.draw("box", 140, 420, 420, 600, "这一块")
            stage.draw("arrow", 620, 200, 900, 330, "拖到这里")
            stage.caption("你好，我是小羽")
            stage.snapshot(to: out.appendingPathComponent("stage-short.png"))
            stage.caption("发送按钮在右下角，我圈出来了。这一句长一点，看看换行和字号是不是合适，再长一些就该缩小字号了。")
            stage.snapshot(to: out.appendingPathComponent("stage-long.png"))
            let card = Card()
            card.metering = true
            card.typable = true
            card.stoppable = true
            for step in 0..<5 { card.level(Float(-50 + step * 9)) }
            card.show(L.t("在听", "Listening"), "")
            card.snapshot(to: out.appendingPathComponent("card-pill.png"))
            card.show("不拦就继续", "要点「发送」吗？\n它的名字里有「发送」，这类操作做了可能收不回来。", asking: true, proceedAfter: 6)
            card.snapshot(to: out.appendingPathComponent("card-confirm.png"))
            card.show("打字", "回车提交，Esc 取消。对话还开着。")
            card.beginInput()
            card.snapshot(to: out.appendingPathComponent("card-typing.png"))
            //  真在用的几句长话，按当前界面语言画：换语言后看有没有折行、溢出（-language en / -language zh）
            let plain = Card()
            plain.show(L.t("羽瞳已就绪", "Xiaoyu Live is ready"), L.t("点一下 ⌥Space 开始对话，直接说，随时可以打断；再点一下结束。", "Press ⌥Space to start, then just talk — interrupt any time. Press again to end.") + L.t("（演练模式：只告诉你它打算做什么，不动手）", " (Rehearsal mode: it only tells you what it would do.)"), linger: 5)
            plain.snapshot(to: out.appendingPathComponent("text-ready.png"))
            plain.show(L.t("正在接通…", "Connecting…"), L.t("麦克风好了，还在等云端。听到「小羽在呢」再说话。", "The microphone is ready; still waiting for the cloud. Speak after you hear her greeting."))
            plain.snapshot(to: out.appendingPathComponent("text-connecting.png"))
            plain.show(L.t("监控已自动关闭", "Monitoring turned off automatically"), L.t("你打开了「钥匙串访问」。小羽不看它，也不操作它。\n用完后说「打开监控」恢复。", "You opened Keychain Access. Xiaoyu doesn't look at it or operate it.\nSay \"turn on monitoring\" when you're done."), linger: 10)
            plain.snapshot(to: out.appendingPathComponent("text-vault.png"))
            plain.show(L.t("羽瞳", "Xiaoyu Live"), L.t("后台连着三次一启动就退出，不再重试。日志在 ~/Library/Logs/XiaoyuLive-backend.log；修好后从菜单里「重启后台」。", "The backend quit right after starting three times in a row, so I stopped retrying. The log is at ~/Library/Logs/XiaoyuLive-backend.log; once it is fixed, choose \"Restart backend\" from the menu."), linger: 15)
            plain.snapshot(to: out.appendingPathComponent("text-trouble.png"))
            let asking = Card()
            asking.stoppable = true
            asking.show(L.t("不拦就继续", "Continues unless you stop it"), L.t("要点「发送」吗？\n它的名字里有「发送」，这类操作做了可能收不回来。", "Click \"Send\"?\nIts name contains \"send\". This kind of action may be hard to undo."), asking: true, proceedAfter: 6)
            asking.snapshot(to: out.appendingPathComponent("text-confirm.png"))
            asking.show(L.t("等你回答", "Waiting for your answer"), L.t("这件事要看屏幕，现在监控关着。\n要打开监控吗？打开后我会看屏幕并把它发给模型。", "This needs the screen, and monitoring is off.\nTurn monitoring on? I will then look at the screen and send it to the model."), asking: true, proceedAfter: 0)
            asking.snapshot(to: out.appendingPathComponent("text-hold.png"))
            let typing = Card()
            typing.typable = true
            typing.show(L.t("打字", "Type"), L.t("回车提交，Esc 取消。对话还开着。", "Return to send, Esc to cancel. The conversation is still open."))
            typing.beginInput()
            typing.snapshot(to: out.appendingPathComponent("text-typing.png"))
            //  菜单栏图标放大八倍画出来看
            let icon = Stage.menuBarIcon()
            if let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 288, pixelsHigh: 144, bitsPerSample: 8, samplesPerPixel: 4,
                                             hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0),
               let context = NSGraphicsContext(bitmapImageRep: bitmap) {
                NSGraphicsContext.current = context
                NSColor(white: 0.92, alpha: 1).setFill()
                NSRect(x: 0, y: 0, width: 288, height: 144).fill()
                icon.draw(in: NSRect(x: 0, y: 0, width: 144, height: 144))
                icon.draw(in: NSRect(x: 180, y: 54, width: 36, height: 36))
                icon.draw(in: NSRect(x: 240, y: 63, width: 18, height: 18))
                NSGraphicsContext.current = nil
                try? bitmap.representation(using: .png, properties: [:])?.write(to: out.appendingPathComponent("menubar.png"))
            }
            exit(0)
        }
        if let at = CommandLine.arguments.firstIndex(of: "--demo-wake") {
            Task { @MainActor in
                await wake.preload()
                demoWake(at: at)
            }
            return
        }
        if CommandLine.arguments.contains("--demo-stage") {
            //  不连小羽、不动任何应用：把屏幕上那一层的几样东西各演一遍，看样子用
            let stage = Stage()
            let card = Card()
            card.metering = true
            card.typable = true
            card.stoppable = true
            card.show(L.t("在听", "Listening"), "")
            var beat = 0
            Timer.scheduledTimer(withTimeInterval: 0.06, repeats: true) { _ in beat += 1; card.level(Float(-50 + 30 * abs(sin(Double(beat) / 4)))) }
            let steps: [(Double, () -> Void)] = [
                (0.5, { stage.caption("你好，我是小羽") }),
                (1.6, { stage.point(420, 300) }), (2.4, { stage.point(760, 520) }), (3.2, { stage.point(300, 620) }),
                (4.0, { stage.mark(760, 520, "点这里") }), (4.2, { stage.mark(980, 240, "") }),
                (4.6, { stage.caption("发送按钮在右下角，我圈出来了。这一句长一点，看看换行和字号是不是合适。") }),
                (5.2, { card.show("要你点头", "这个元素叫「发送」（含「发送」）\n要执行「click #2」吗？\n4 秒内不点取消就继续。", asking: true, proceedAfter: 4) }),
            ]
            for (at, work) in steps { DispatchQueue.main.asyncAfter(deadline: .now() + at, execute: work) }
            let hold = Double(CommandLine.arguments.last ?? "") ?? 8
            DispatchQueue.main.asyncAfter(deadline: .now() + hold) { exit(0) }
            return
        }
        if CommandLine.arguments.contains("--selftest-audio") {
            Realtime().selftest()
            exit(0)
        }
        if let at = CommandLine.arguments.firstIndex(of: "--selftest-capture") {
            let seconds = at + 1 < CommandLine.arguments.count ? (Double(CommandLine.arguments[at + 1]) ?? 12) : 12
            Realtime().capturetest(seconds: seconds)
            exit(0)
        }
        //  只留一个实例：第二个起来会重新绑定 socket，把第一个的连接入口顶掉，快捷键也会撞
        let mine = ProcessInfo.processInfo.processIdentifier
        let others = NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "app.xiaoyu.live")
            .filter { $0.processIdentifier != mine && !$0.isTerminated }
        if !others.isEmpty {
            NSApp.terminate(nil)
            return
        }
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        //  菜单栏上是那枚箭头的单色版（只留轮廓，颜色跟着系统深浅走），和应用图标配套
        item.button?.image = Stage.menuBarIcon()
        item.button?.toolTip = L.t("羽瞳", "Xiaoyu Live")
        let menu = NSMenu()
        menu.addItem(withTitle: L.t("轻点 \(talk.label) 说话（说完自动提交），或按住说、松开提交", "Tap \(talk.label) to talk, or hold it and release to send"), action: nil, keyEquivalent: "")
        menu.addItem(withTitle: L.t("干活时两次 Esc 停止", "Press Esc twice to stop a task"), action: nil, keyEquivalent: "")
        menu.addItem(.separator())
        let speak = NSMenuItem(title: L.t("出声回话（关掉就只在屏幕上显示文字）", "Speak replies aloud (off: text on screen only)"), action: #selector(toggleSpeak), keyEquivalent: "")
        speak.target = self
        speak.state = Voice.enabled ? .on : .off
        menu.addItem(speak)
        speakItem = speak
        let keep = NSMenuItem(title: L.t("连续对话（做完一件接着听下一句）", "Keep listening after each task"), action: #selector(toggleContinuous), keyEquivalent: "")
        keep.target = self
        keep.state = AppDelegate.continuous ? .on : .off
        menu.addItem(keep)
        continueItem = keep
        let home = NSMenuItem(title: L.t("小标回到顶部正中", "Move the badge back to top center"), action: #selector(resetCard), keyEquivalent: "")
        home.target = self
        menu.addItem(home)
        menu.addItem(.separator())
        let watch = NSMenuItem(title: L.t("看屏幕（关掉后不截屏、不把屏幕发给模型，只告诉她你在哪个应用里；也可以直接说「关闭监控」「打开监控」）", "Watch the screen (off: no screenshots, nothing sent to the model)"), action: #selector(toggleWatch), keyEquivalent: "")
        watch.target = self
        watch.state = WatchBadge.on ? .on : .off
        menu.addItem(watch)
        watchItem = watch
        //  没设过 = 自动：后台启动时看系统语言，不是英语就开
        let english = (Locale.preferredLanguages.first ?? "zh").lowercased().hasPrefix("en")
        let tolerant = NSMenuItem(title: L.t("非英文环境容错（听成英文词、人名同音字）", "Tolerate misheard non-English speech"), action: #selector(toggleTolerance), keyEquivalent: "")
        tolerant.target = self
        tolerant.state = (UserDefaults.standard.string(forKey: "tolerance") ?? (english ? "off" : "on")) == "on" ? .on : .off
        menu.addItem(tolerant)
        toleranceItem = tolerant
        let greet = NSMenuItem(title: L.t("接通语音时打个招呼", "Greet me when voice connects"), action: #selector(toggleGreeting), keyEquivalent: "")
        greet.target = self
        greet.state = Greeter.enabled ? .on : .off
        menu.addItem(greet)
        greetItem = greet
        let state = NSMenuItem(title: L.t("后台：正在连接…", "Backend: connecting…"), action: nil, keyEquivalent: "")
        menu.addItem(state)
        backendItem = state
        let usage = NSMenuItem(title: Usage.summary, action: nil, keyEquivalent: "")
        menu.addItem(usage)
        usageItem = usage
        let act = NSMenuItem(title: L.t("真的动手（关掉就只演练：说出打算做什么，不碰界面）", "Really act (off: rehearse only, touch nothing)"), action: #selector(toggleAct), keyEquivalent: "")
        act.target = self
        act.state = Backend.act ? .on : .off
        menu.addItem(act)
        actItem = act
        //  默认关。开着时用哪个模型：defaults write app.xiaoyu.live reviewModel <服务商/模型>
        let review = NSMenuItem(title: L.t("动手前再让一个模型把关（每步慢半秒；应用名和按钮名会发给它）", "Second model reviews each action (slower; sends app and button names)"), action: #selector(toggleReview), keyEquivalent: "")
        review.target = self
        review.state = (UserDefaults.standard.string(forKey: "reviewModel") ?? "").isEmpty ? .off : .on
        menu.addItem(review)
        reviewItem = review
        let again = NSMenuItem(title: L.t("重启后台", "Restart backend"), action: #selector(restartBackend), keyEquivalent: "")
        again.target = self
        menu.addItem(again)
        if Backend.bundled {
            let key = NSMenuItem(title: L.t("设置 OpenAI 密钥…", "Set OpenAI API key…"), action: #selector(setKey), keyEquivalent: "")
            key.target = self
            menu.addItem(key)
        }
        let forget = NSMenuItem(title: L.t("清空记住的同意与拒绝", "Forget remembered approvals and refusals"), action: #selector(forgetApps), keyEquivalent: "")
        forget.target = self
        menu.addItem(forget)
        //  两种语言的人都得认得出这一项，所以标题两种文字都写
        let language = NSMenuItem(title: "语言 / Language", action: nil, keyEquivalent: "")
        let languages = NSMenu()
        for (value, title) in [("", L.t("跟随系统", "Follow the system")), ("zh", "中文"), ("en", "English")] {
            let choice = NSMenuItem(title: title, action: #selector(chooseLanguage(_:)), keyEquivalent: "")
            choice.target = self
            choice.representedObject = value
            choice.state = L.chosen == value ? .on : .off
            languages.addItem(choice)
        }
        language.submenu = languages
        menu.addItem(language)
        let login = NSMenuItem(title: L.t("登录时自动启动", "Open at login"), action: #selector(toggleLogin), keyEquivalent: "")
        login.target = self
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        menu.addItem(login)
        loginItem = login
        menu.addItem(.separator())
        menu.addItem(withTitle: L.t("退出羽瞳", "Quit Xiaoyu Live"), action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.menu = menu
        statusItem = item

        link.onConnection = { [weak self] up in
            guard let self else { return }
            self.connected = up
            self.backendItem?.title = up ? L.t("后台：已连上", "Backend: connected") : L.t("后台：没连上", "Backend: not connected")
            // 直接换后台时不一定先断线。旧的取屏和动画都到此为止，等新后台就绪。
            self.watchReady = false
            self.badge.hide()
            Journal.note(up ? "小羽连上了" : "小羽断开了")
            //  断了、又不是我们正在换后台：等一下还没人连就自己拉一个
            if !up { DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in self?.ensureBackend() } }
            if !up && (self.realtime.active || self.connectingVoice) { self.endRealtime(L.t("小羽断开了，已停止收听。", "Xiaoyu disconnected; stopped listening.")) }
            self.setBusy(false)
        }
        link.onMessage = { [weak self] message in self?.handle(message) }
        do { try link.start(); started = true } catch {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("起不来本地连接：\(error.localizedDescription)", "Couldn't open the local connection: \(error.localizedDescription)"), linger: 8)
        }
        backend.wanted = { [weak self] in !(self?.connected ?? true) }
        backend.onTrouble = { [weak self] text in
            Journal.note("后台：\(text)")
            self?.backendItem?.title = L.t("后台：起不来（看日志）", "Backend: failed to start (see the log)")
            self?.card.show(L.t("羽瞳", "Xiaoyu Live"), text, linger: 15)
        }
        //  给已经在跑的后台一点时间连上来（开发时手动跑的那种）；没人连就自己拉
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in self?.ensureBackend() }

        dictation.onPartial = { [weak self] text in
            guard let self, self.listening else { return }
            if !text.isEmpty {
                self.lastHeard = Date()
                self.heardSomething = true
            }
            self.card.show(L.t("在听…", "Listening…"), text.isEmpty ? L.t("（请说）", "(go ahead)") : text)
        }
        voice.onQuiet = { [weak self] in self?.maybeListenAgain() }
        dictation.onFinal = { [weak self] text in self?.heard(text) }
        recorder.onProblem = { [weak self] text in self?.dictation.onProblem?(text) }
        recorder.onLevel = { [weak self] level in
            guard let self, self.listening, self.cloud else { return }
            self.loudest = max(self.loudest, level)
            if level > self.voiceLevel {
                self.lastHeard = Date()
                self.heardSomething = true
            }
            self.levelTick += 1
            if self.levelTick % 3 == 0 {
                //  云端识别没有边说边出的字，用音量条让人知道它在听
                let bars = max(0, min(12, Int((level + 60) / 4)))
                self.card.show(L.t("在听…", "Listening…"), String(repeating: "▮", count: bars) + String(repeating: "▯", count: 12 - bars))
            }
        }
        recorder.onClip = { [weak self] url, seconds in self?.recorded(url, seconds) }
        realtime.onSpeechStarted = { [weak self] in
            guard let self else { return }
            self.lastVoice = Date()
            self.tellFrontApp()
            if self.busy && !self.steering {
                //  干活途中开口：先让小羽停手等着，听完再说
                self.steering = true
                self.link.send(["type": "hold"])
                Journal.note("实时语音：听到声音，让小羽先等着")
            }
            //  只是一声响动、一点回声，后面没有成句的话跟上：别让小羽一直按着等（后台那头最长会等 30 秒）
            self.holdWatch?.invalidate()
            self.holdWatch = Timer.scheduledTimer(withTimeInterval: 3, repeats: false) { [weak self] _ in
                guard let self, self.steering, self.busy, !self.card.asking else { return }
                Journal.note("实时语音：三秒没听出话来")
                self.endSteer()
            }
        }
        realtime.onStopWord = { [weak self] in
            guard let self, self.busy else { return }
            Journal.note("实时语音：听到叫停，立刻停")
            self.link.send(["type": "stop"])
        }
        realtime.onUserText = { [weak self] text in
            Journal.note("实时语音：用户说了 \(text.count) 个字")
            guard let self else { return }
            self.holdWatch?.invalidate()
            //  他说的原话交给后台一份：同意框开着时「可以」「不要」就是回答；「打开监控」「关闭监控」也从这里认，
            //  不指望语音模型转交
            self.link.send(["type": "overheard", "text": text])
            if self.busy && self.card.asking { return }
            self.card.show(L.t("你说", "You said"), text, linger: 4)
        }
        realtime.onReply = { [weak self] text in
            //  它说的话用屏幕上的大字显示，小标不为这个展开
            self?.lastVoice = Date()
            self?.stage.caption(text)
        }
        realtime.onLevel = { [weak self] level in self?.card.level(level) }
        realtime.silent = !Voice.enabled
        card.onType = { [weak self] in
            guard let self, self.realtime.active, !self.voiceTyping else { return }
            Journal.note("对话中改为打字")
            self.voiceTyping = true
            self.lastVoice = Date()
            self.card.show(L.t("打字", "Type"), L.t("回车提交，Esc 取消。对话还开着。", "Return to send, Esc to cancel. The conversation is still open."))
            self.card.beginInput()
            self.refreshStop()
        }
        realtime.onTurn = { [weak self] calls in self?.voiceTurn(calls) }
        realtime.onIgnored = { [weak self] text in
            //  她正干着活，他说了一句成句的话而语音模型没转交：当成插话交给后台，不让这句话白说
            guard let self, self.busy, !self.card.asking, text.count >= 4 else { return false }
            Journal.note("实时语音：这句没被转交，当插话交给小羽（\(text.count) 个字）")
            self.link.send(["type": "utterance", "text": text, "app": self.targetApp, "onDevice": false])
            self.steering = false
            return true
        }
        realtime.onClosed = { [weak self] reason in self?.endRealtime(reason) }
        realtime.onAudioUp = { [weak self] in
            guard let self else { return }
            Journal.note("唤醒：麦克风已起（按键后 \(Int(Date().timeIntervalSince(self.wakePressedAt) * 1000)) 毫秒）")
            if !self.wake.active && !self.voiceIsReady {
                self.card.show(L.t("正在接通…", "Connecting…"), L.t("麦克风好了，还在等云端。听到「小羽在呢」再说话。", "The microphone is ready; still waiting for the cloud. Speak after you hear her greeting."))
            }
        }
        realtime.onReady = { [weak self] in self?.voiceReady() }
        // 预热不阻塞快捷键注册。极早按键时仍可用原来的状态卡片。
        Task { @MainActor in await wake.preload() }
        wake.onAwake = { [weak self] in
            guard let self, self.realtime.active else { return }
            //  提示音和当前语言的问候是素材自带的，和她的口型对得上；经对话的放音通道放，回声消除认得，不会被收回去。
            //  关了问候或关了出声就不放
            if Greeter.enabled, Voice.enabled, let sound = Wake.readySound {
                self.realtime.play(file: sound)
                Journal.note("唤醒：放问候语（过场自带）")
            }
        }
        wake.onFinished = { [weak self] in
            guard let self else { return }
            HotKeys.shared.unregister(id: self.wakeEscapeID)
            guard self.realtime.active else { return }
            self.card.show(L.t("在听 · 可以说话了", "Listening · go ahead"), L.t("再点一次 \(self.talk.label) 结束。", "Press \(self.talk.label) again to end."), linger: 4)
        }
        wake.onBroken = { [weak self] in
            guard let self else { return }
            HotKeys.shared.unregister(id: self.wakeEscapeID)
            if self.voiceIsReady { self.greetAndShow() } else { self.card.show(L.t("正在接通…", "Connecting…"), L.t("稍等几秒，现在还听不见。听到「小羽在呢」再说话。", "Give it a few seconds, she can't hear you yet. Speak after you hear her greeting.")) }
        }
        dictation.onProblem = { [weak self] text in
            Journal.note("听写出问题：\(text)")
            self?.stopEndpointing()
            self?.listening = false
            self?.card.endInput()
            self?.endSteer()
            self?.refreshStop()
            self?.card.show(L.t("羽瞳", "Xiaoyu Live"), text, linger: 8)
        }
        card.onTyping = { [weak self] in
            //  开始打字了：不再听，也不再按停顿自动提交，等回车
            guard let self, self.listening else { return }
            Journal.note("改为打字")
            self.stopEndpointing()
            self.listening = false
            self.stopEars()
            self.composing = true
            self.card.show(L.t("打字", "Type"), L.t("回车提交，Esc 取消。", "Return to send, Esc to cancel."))
            self.refreshStop()
        }
        card.onSubmit = { [weak self] text in
            guard let self else { return }
            if self.voiceTyping {
                self.voiceTyping = false
                self.card.endInput()
                self.refreshStop()
                guard !text.isEmpty, self.realtime.active else { self.card.hide(); return }
                Journal.note("对话中打字提交：\(text.count) 个字")
                self.lastVoice = Date()
                self.card.show(L.t("你打字", "You typed"), text, linger: 4)
                //  全双工的那一类不收文字：这句直接在这边分路。另一类当成用户说的一句话交给模型
                if self.realtime.isDuplex { self.voiceTurn([Realtime.route(Realtime.typedCall, text)]) }
                else { self.realtime.sendText(text) }
                return
            }
            if text.isEmpty {
                //  空着按回车：还在听就当"我说完了"，否则算取消
                if self.listening { self.submit() } else { self.cancelInput() }
                return
            }
            Journal.note("打字提交：\(text.count) 个字，目标应用 \(self.targetApp)")
            if self.listening {
                self.stopEndpointing()
                self.listening = false
                self.stopEars()
            }
            self.composing = false
            self.card.endInput()
            self.deliver(text, onDevice: true)
        }
        card.onCancel = { [weak self] in
            guard let self else { return }
            if self.voiceTyping {
                self.voiceTyping = false
                self.card.endInput()
                self.card.hide()
                self.refreshStop()
                return
            }
            self.cancelInput()
        }
        card.onStop = { [weak self] in
            guard let self else { return }
            if self.realtime.active || self.connectingVoice {
                if self.busy { self.link.send(["type": "stop"]) }
                self.endRealtime(L.t("已停止收听。", "Stopped listening."))
                return
            }
            if self.busy && !self.listening && !self.composing {
                Journal.note("点了停止")
                self.link.send(["type": "stop"])
                self.voice.hush()
                self.wantsFollowUp = false
                self.card.show(L.t("已停止", "Stopped"), L.t("正在停下。", "Stopping."), linger: 4)
            } else {
                self.cancelInput()
            }
        }
        card.onAnswer = { [weak self] allowed in
            self?.link.send(["type": "confirm", "allow": allowed])
            self?.card.show(allowed ? L.t("继续", "Continuing") : L.t("已取消", "Cancelled"), allowed ? L.t("好，接着做。", "OK, carrying on.") : L.t("这一步没有执行。", "This step was not done."), linger: allowed ? 0 : 4)
        }

        //  按下开始听，松开交出去
        let registered = HotKeys.shared.register(id: talkID, key: talk.key, modifiers: talk.modifiers) { [weak self] pressed in
            pressed ? self?.talkDown() : self?.talkUp()
        }
        Journal.note("启动：说话键 \(talk.label)，注册\(registered ? "成功" : "失败")，pid \(ProcessInfo.processInfo.processIdentifier)")
        if !registered {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("说话键 \(talk.label) 被别的应用占用了，注册不上。换一个：defaults write app.xiaoyu.live shortcut ctrl+shift+space，然后重开羽瞳。", "The talk key \(talk.label) is taken by another app. Pick another one: defaults write app.xiaoyu.live shortcut ctrl+shift+space, then reopen Xiaoyu Live."), linger: 15)
        } else if let wrong = Shortcut.configured().1 {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("配置的说话键「\(wrong)」看不懂，先用默认的 \(talk.label)。", "I can't read the configured talk key \(wrong); using the default \(talk.label)."), linger: 10)
        }
        Dictation.authorize { [weak self] problem in
            Journal.note("授权：\(problem ?? "麦克风与语音识别都已允许")")
            if let problem { self?.card.show(L.t("羽瞳", "Xiaoyu Live"), problem, linger: 12) }
        }
    }

    @objc private func toggleContinuous() {
        AppDelegate.continuous.toggle()
        continueItem?.state = AppDelegate.continuous ? .on : .off
        Journal.note("连续对话：\(AppDelegate.continuous ? "开" : "关")")
    }

    @objc private func resetCard() { card.resetPlace() }

    private func ensureBackend() {
        guard started, !connected, !backend.running else { return }
        guard Backend.configured else {
            backendItem?.title = L.t("后台：没连上（还没安装后台命令）", "Backend: not connected (backend command not installed)")
            return
        }
        //  独立安装版第一次拉后台前做两件事：把辅助应用装到位，确认密钥配了。
        //  没配密钥就拉后台只会得到一串看不懂的报错，不如先问
        guard Backend.bundled, !keyReady else { backend.start(); return }
        guard !checkingKey else { return }
        checkingKey = true
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let note = HelperInstall.ensure()
            let found = Bundled.setup(["check"]).status == 0
            DispatchQueue.main.async {
                guard let self else { return }
                if let note { Journal.note(note) }
                self.checkingKey = false
                if found {
                    self.keyReady = true
                    if !self.connected, !self.backend.running { self.backend.start() }
                } else {
                    self.backendItem?.title = L.t("后台：还没填 OpenAI 密钥", "Backend: no OpenAI API key yet")
                    self.askKey(first: true)
                }
            }
        }
    }

    /// 羽瞳自己没有配置文件：密钥写进小羽的用户配置，装了小羽的人两边共用一份，不用填两次。
    @objc private func setKey() { askKey(first: false) }

    private func askKey(first: Bool) {
        let alert = NSAlert()
        alert.messageText = first ? L.t("先填一个 OpenAI 密钥", "Enter an OpenAI API key first") : L.t("设置 OpenAI 密钥", "Set OpenAI API key")
        alert.informativeText = L.t("""
        羽瞳用这个密钥直接调用 OpenAI 的模型：实时语音（默认 gpt-realtime-2.1）、看屏幕动手（默认 gpt-6.3-astra）、\
        问候语的语音合成。费用由 OpenAI 按你的账号收取。
        密钥保存在这台电脑上小羽的用户配置里（仅本人可读），不会发给别处；已经装了小羽并配过的话不用再填。
        """, """
        Xiaoyu Live uses this key to call OpenAI models directly: realtime voice (gpt-realtime-2.1 by default), \
        looking at the screen and acting (gpt-6.3-astra by default), and speech synthesis for the greeting. \
        OpenAI bills your account for the usage.
        The key is stored on this Mac in Xiaoyu's user configuration (readable only by you) and is sent nowhere else. \
        If you already installed and configured Xiaoyu, you don't need to enter it again.
        """)
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 380, height: 24))
        field.placeholderString = "sk-…"
        alert.accessoryView = field
        alert.addButton(withTitle: L.t("保存", "Save"))
        alert.addButton(withTitle: first ? L.t("以后再说", "Later") : L.t("取消", "Cancel"))
        alert.window.initialFirstResponder = field
        NSApp.activate(ignoringOtherApps: true)
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let key = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !key.isEmpty else { return }
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let done = Bundled.setup(["save"], input: key)
            DispatchQueue.main.async {
                guard let self else { return }
                guard done.status == 0 else {
                    self.card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("密钥没存上：\(done.output.isEmpty ? "原因不明" : done.output)", "The key wasn't saved: \(done.output.isEmpty ? "unknown reason" : done.output)"), linger: 12)
                    return
                }
                Journal.note("密钥：已写进小羽的用户配置")
                self.keyReady = true
                self.backendItem?.title = L.t("后台：正在连接…", "Backend: connecting…")
                if self.connected && !self.backend.running {
                    self.card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("密钥已保存。现在连着的后台不是这个应用拉起的，重启它才会用上新密钥。", "Key saved. The backend connected now wasn't started by this app; restart it to pick up the new key."), linger: 10)
                } else {
                    self.backend.restart()
                }
            }
        }
    }

    @objc private func toggleAct() {
        Backend.act.toggle()
        actItem?.state = Backend.act ? .on : .off
        if backend.running {
            backend.restart()
        } else if connected {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("现在连着的后台不是这个应用拉起的，这个开关管不到它；它是按自己启动时的参数跑的。", "The backend connected now wasn't started by this app, so this switch can't reach it; it runs with the options it was started with."), linger: 10)
        }
    }

    /// 用户切了"看不看屏幕"（菜单里点的，或对她说的）。fromBackend = 这次是后台告诉我们的，不用再告诉它。
    /// lasting=false：只在这一次运行里关着，不改用户存下来的选择（钥匙串触发的自动关闭）。
    private func setWatch(_ on: Bool, fromBackend: Bool = false, saying: String? = nil, lasting: Bool = true) {
        //  要打开监控而钥匙串正在最前面：先把它收起来，不让它进画面
        if on { tuckVault() }
        let changed = WatchBadge.on != on
        if lasting || on { WatchBadge.on = on } else { WatchBadge.held = true }
        watchItem?.state = on ? .on : .off
        if changed && watchReady { badge.show(on, animated: true) }
        Journal.note("看屏幕：\(on ? "开" : "关")")
        toldFront = ""
        //  语音对话开着：让她知道状态变了，并照实说一句（这句话是后台转交来的那种，由后台的回话去说）
        if changed && realtime.active && pendingCall == nil {
            realtime.say(saying ?? (on ? L.t("监控已打开。", "Monitoring is on.") : L.t("监控已关闭，我不看屏幕了。", "Monitoring is off. I'm not looking at the screen.")))
        } else if changed, let saying, realtime.active {
            realtime.say(saying)
        }
        if !fromBackend { link.send(["type": "watch", "on": on]) }
    }

    @objc private func toggleTolerance() {
        let on = toleranceItem?.state != .on
        UserDefaults.standard.set(on ? "on" : "off", forKey: "tolerance")
        toleranceItem?.state = on ? .on : .off
        //  开关在后台启动时定，所以要重启它；下次接通语音起生效
        if backend.running { backend.restart() }
    }

    @objc private func toggleGreeting() {
        Greeter.enabled.toggle()
        greetItem?.state = Greeter.enabled ? .on : .off
    }

    /// 监控关着时她看不到屏幕，连用户在哪个应用里都不知道。用户开口时把最前面那个应用的名字告诉语音模型：
    /// 只有名字——不带窗口标题（里面常有文档名、聊天对象），不带鼠标位置（看不到屏幕时没用）。名字没变不重发。
    /// 监控开着时不用：看屏幕的那一半本来就知道。
    private var toldFront = ""
    private func tellFrontApp() {
        guard !WatchBadge.on, let front = NSWorkspace.shared.frontmostApplication,
              front.bundleIdentifier != Bundle.main.bundleIdentifier, !AppDelegate.isVault(front),
              let name = front.localizedName, !name.isEmpty, name != toldFront else { return }
        toldFront = name
        realtime.context("用户现在在「\(name)」这个应用里。你看不到屏幕，只知道这个名字。")
        Journal.note("监控关着：告诉语音模型前台应用")
    }

    @objc private func toggleWatch() {
        setWatch(!WatchBadge.on)
        card.show(L.t("羽瞳", "Xiaoyu Live"), WatchBadge.on ? L.t("已打开监控。你说话时小羽会看屏幕。", "Monitoring is on. Xiaoyu looks at the screen when you speak.") : L.t("已关闭监控。小羽不再看屏幕，也不会把屏幕发给模型。", "Monitoring is off. Xiaoyu no longer looks at the screen or sends it to the model."), linger: 5)
    }

    @objc private func toggleReview() {
        let on = !(UserDefaults.standard.string(forKey: "reviewModel") ?? "").isEmpty
        if on { UserDefaults.standard.removeObject(forKey: "reviewModel") } else { UserDefaults.standard.set("deepseek/deepseek-flash", forKey: "reviewModel") }
        reviewItem?.state = on ? .off : .on
        if backend.running {
            backend.restart()
        } else if connected {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("现在连着的后台不是这个应用拉起的，这个开关管不到它；给它加 --review 再启动。", "The backend connected now wasn't started by this app, so this switch can't reach it; start it with --review."), linger: 10)
        }
    }

    /// 换界面语言。菜单、卡片、后台的语言都是启动时定的：存下选择，自己重开一次。
    @objc private func chooseLanguage(_ sender: NSMenuItem) {
        let value = sender.representedObject as? String ?? ""
        guard value != L.chosen else { return }
        if value.isEmpty { UserDefaults.standard.removeObject(forKey: "language") } else { UserDefaults.standard.set(value, forKey: "language") }
        UserDefaults.standard.synchronize()
        Journal.note("界面语言：改成 \(value.isEmpty ? "跟随系统" : value)，重开应用")
        let again = Process()
        again.executableURL = URL(fileURLWithPath: "/bin/sh")
        //  等这一个退干净再开：路径经参数传进去，不拼进命令
        again.arguments = ["-c", "sleep 1; /usr/bin/open \"$0\"", Bundle.main.bundlePath]
        try? again.run()
        NSApp.terminate(nil)
    }

    @objc private func restartBackend() {
        if connected && !backend.running {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("现在连着的后台不是这个应用拉起的。先把它停掉，这边会自己拉一个。", "The backend connected now wasn't started by this app. Stop it first and this app will start its own."), linger: 10)
            return
        }
        backend.restart()
    }

    @objc private func forgetApps() {
        guard connected else { card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("后台没连上，没法清。", "The backend isn't connected, so nothing was cleared."), linger: 6); return }
        link.send(["type": "forget_apps"])
        card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("已清空。之前点过的同意和拒绝都不算了，遇到会再问。", "Cleared. Earlier approvals and refusals no longer count; I'll ask again."), linger: 6)
    }

    @objc private func toggleLogin() {
        do {
            if SMAppService.mainApp.status == .enabled { try SMAppService.mainApp.unregister() } else { try SMAppService.mainApp.register() }
        } catch {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("改不了登录项：\(error.localizedDescription)", "Couldn't change the login item: \(error.localizedDescription)"), linger: 8)
        }
        loginItem?.state = SMAppService.mainApp.status == .enabled ? .on : .off
    }

    @objc private func toggleSpeak() {
        Voice.enabled.toggle()
        speakItem?.state = Voice.enabled ? .on : .off
        realtime.silent = !Voice.enabled
        if !Voice.enabled { voice.hush() }
    }

    func applicationDidChangeScreenParameters(_ notification: Notification) {
        badge.relayout()
    }

    func applicationWillTerminate(_ notification: Notification) {
        backend.stop()
        realtime.stop()
        voice.hush()
        stopEars()
        //  没起成（让位给已有实例）的那一个不能去删别人的 socket
        if started { link.stop() }
    }

    // MARK: 说话

    private func talkDown() {
        //  人要开口了：先闭嘴，哪怕这次因为别的原因没能开始听
        voice.hush()
        pressedAt = Date()
        if !realtimeModel.isEmpty {
            //  实时语音：点一下开始对话，再点一下结束
            toggleRealtime()
            return
        }
        Journal.note("说话键按下：connected=\(connected) busy=\(busy) listening=\(listening) handsFree=\(handsFree)")
        if composing {
            //  打着字时再点一下 = 提交打的字
            card.commit()
            return
        }
        if listening {
            //  免按住地听着时再点一下 = "我说完了"，不必等停顿
            if handsFree { submit() }
            return
        }
        beginListening(prompt: L.t("（请说）", "(go ahead)"))
    }

    private func talkUp() {
        if !realtimeModel.isEmpty { return }
        let held = Date().timeIntervalSince(pressedAt)
        Journal.note(String(format: "说话键松开：listening=\(listening) 按了 %.2f 秒", held))
        guard listening, !handsFree else { return }
        if held < tapSeconds {
            //  轻点：手可以拿开了，说完停一下就自动交出去
            startEndpointing()
            card.show(L.t("在听…", "Listening…"), L.t("（请说，说完停一下会自动提交；或者直接打字）", "(go ahead — it's sent when you pause; or just type)"))
            card.beginInput()
        } else {
            submit()
        }
    }

    @discardableResult
    private func beginListening(prompt: String) -> Bool {
        guard connected else {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("后台还没连上。等几秒再试，或在菜单里「重启后台」。", "The backend isn't connected yet. Try again in a few seconds, or choose \"Restart backend\" from the menu."), linger: 8)
            return false
        }
        if busy {
            //  干活途中开口 = 插话：让小羽下一个动作先等着，说完再按这句话继续
            steering = true
            link.send(["type": "hold"])
            Journal.note("插话：让小羽先等着")
        }
        //  开始听那一刻的前台应用就是"这句话说的是哪个应用"；说完时用户可能已经切走了
        let front = NSWorkspace.shared.frontmostApplication
        targetApp = front?.bundleIdentifier ?? front?.localizedName ?? ""
        listening = true
        handsFree = false
        heardSomething = false
        listenStarted = Date()
        lastHeard = Date()
        card.show(busy ? L.t("插话…", "Interrupting…") : L.t("在听…", "Listening…"), prompt)
        loudest = -100
        if cloud { recorder.start() } else { dictation.start() }
        refreshStop()
        return true
    }

    /// 免按住：盯着"多久没有新的字"。说过话之后停顿够久就交出去；一直没人说话就收起来。
    private func startEndpointing() {
        handsFree = true
        endpointTimer?.invalidate()
        endpointTimer = Timer.scheduledTimer(withTimeInterval: 0.15, repeats: true) { [weak self] _ in
            guard let self, self.listening, self.handsFree else { return }
            let now = Date()
            if self.heardSomething {
                if now.timeIntervalSince(self.lastHeard) >= self.pauseSeconds { self.submit() }
            } else if now.timeIntervalSince(self.listenStarted) >= self.silenceSeconds {
                Journal.note("免按住：\(Int(self.silenceSeconds)) 秒没人说话，不听了")
                self.stopEndpointing()
                self.listening = false
                self.stopEars()
                self.card.hide()
                self.endSteer()
                self.refreshStop()
            }
        }
    }

    private func stopEndpointing() {
        endpointTimer?.invalidate()
        endpointTimer = nil
        handsFree = false
    }

    private func submit() {
        guard listening else { return }
        stopEndpointing()
        card.show(L.t("在听…", "Listening…"), L.t("（整理中）", "(working it out)"))
        if cloud { recorder.finish() } else { dictation.finish() }
    }

    /// 连续对话：一件事做完、话也念完了，接着听下一句。没人说话会自己收起来，不会一直开着麦。
    private func maybeListenAgain() {
        //  实时语音开着时它自己一直在听：再起一路系统听写，同一句话会被交上去两遍（一遍当新任务、一遍当插话）
        guard AppDelegate.continuous, wantsFollowUp, connected, !busy, !listening, !voice.speaking,
              !realtime.active, !connectingVoice else { return }
        wantsFollowUp = false
        Journal.note("连续对话：接着听")
        if beginListening(prompt: L.t("（接着说；\(Int(silenceSeconds)) 秒没人说话就不听了）", "(keep going; I stop listening after \(Int(silenceSeconds)) seconds of silence)")) { startEndpointing() }
    }

    private func heard(_ text: String) {
        Journal.note("听写结果：\(text.count) 个字，本机识别=\(dictation.onDevice)，目标应用 \(targetApp)")
        guard listening else { return }
        stopEndpointing()
        listening = false
        card.endInput()
        refreshStop()
        guard !text.isEmpty else {
            endSteer()
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("没听清。点一下 \(talk.label) 再说一次。", "I didn't catch that. Press \(talk.label) and say it again."), linger: 4)
            return
        }
        deliver(text, onDevice: dictation.onDevice)
    }

    // MARK: 实时语音

    private func toggleRealtime() {
        if realtime.active || connectingVoice {
            endRealtime(L.t("已停止收听。", "Stopped listening."))
            return
        }
        guard connected else {
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("后台还没连上。等几秒再试，或在菜单里「重启后台」。", "The backend isn't connected yet. Try again in a few seconds, or choose \"Restart backend\" from the menu."), linger: 8)
            return
        }
        connectingVoice = true
        wakePressedAt = Date()
        Journal.note("唤醒：按下说话键")
        //  接通要三到五秒。这几秒里她还听不见：放「一羽初醒」的过场，她睁眼才是可以说了。
        //  过场放不了（素材不在、关掉了、系统开着减少动态效果）就还是那张卡片，明说还不能说话
        if wake.begin(pressedAt: wakePressedAt, muted: !Voice.enabled, label: talk.label) {
            card.hide()
            if !busy {
                HotKeys.shared.register(id: wakeEscapeID, key: kVK_Escape, modifiers: 0) { [weak self] pressed in
                    guard pressed, let self, self.wake.active else { return }
                    self.endRealtime(L.t("已取消。", "Cancelled."))
                }
            }
        } else {
            card.show(L.t("正在接通…", "Connecting…"), L.t("稍等几秒，现在还听不见。听到「小羽在呢」再说话。", "Give it a few seconds, she can't hear you yet. Speak after you hear her greeting."))
        }
        link.send(["type": "realtime_secret"])
        //  一直接不通：别让她闭着眼等到天荒地老
        readyTimeout?.invalidate()
        readyTimeout = Timer.scheduledTimer(withTimeInterval: 20, repeats: false) { [weak self] _ in
            guard let self, self.connectingVoice || (self.realtime.active && !self.voiceIsReady) else { return }
            Journal.note("唤醒：20 秒还没接通，放弃")
            self.endRealtime(L.t("接不通，请稍后再试。", "Couldn't connect. Please try again later."))
        }
        refreshStop()
    }

    /// 麦克风和云端都真的好了：这时才让她睁眼、问候、说可以说话了。
    private var voiceIsReady = false
    private func voiceReady() {
        guard realtime.active, !voiceIsReady else { return }
        voiceIsReady = true
        readyTimeout?.invalidate()
        lastVoice = Date()
        Journal.note("唤醒：可以说话了（按键后 \(Int(Date().timeIntervalSince(wakePressedAt) * 1000)) 毫秒）")
        if wake.active {
            wake.ready()
        } else {
            greetAndShow()
        }
    }

    /// 没有过场时的老样子：问候一句，卡片写可以说了。
    private func greetAndShow() {
        let hello = greeter.pick()
        if let hello, Voice.enabled {
            realtime.play(file: hello.file)
            Journal.note("唤醒：放问候语")
        }
        card.show(L.t("在听 · 可以说话了", "Listening · go ahead"), (hello.map { $0.text + "\n" } ?? "") + L.t("再点一次 \(talk.label) 结束。", "Press \(talk.label) again to end."), linger: 4)
    }

    private func endRealtime(_ text: String) {
        readyTimeout?.invalidate()
        voiceIsReady = false
        HotKeys.shared.unregister(id: wakeEscapeID)
        if wake.active {
            Journal.note("唤醒过场：中途收起（\(text)）")
            wake.finish(animated: true)
        }
        greeter.stop()
        toldFront = ""
        stage.pinned = false
        Journal.note("实时语音：结束（\(text)）；送出 \(realtime.sentChunks) 块声音，最响 \(Int(realtime.peakLevel.rounded())) 分贝")
        if let since = voiceSince {
            Usage.add(voice: Date().timeIntervalSince(since))
            voiceSince = nil
            usageItem?.title = Usage.summary
        }
        connectingVoice = false
        realtime.stop()
        if voiceTyping { voiceTyping = false; card.endInput() }
        stage.hideCaption()
        idleTimer?.invalidate()
        idleTimer = nil
        voice.muted = false
        pendingCall = nil
        endSteer()
        //  一次对话结束：小羽那边不把这次做过的事带进下一次
        link.send(["type": "forget"])
        card.resting = busy ? (taskTitle.isEmpty ? L.t("小羽在做", "Xiaoyu is working") : taskTitle) : nil
        if busy { card.show(L.t("小羽", "Xiaoyu"), text + L.t("手上的事还在做，两次 Esc 可以停掉。", " The task is still running; press Esc twice to stop it.")) } else { card.show(L.t("羽瞳", "Xiaoyu Live"), text, linger: 4) }
        refreshStop()
    }

    /// 实时语音模型一轮结束：它要动手就交给小羽，没有就算了。
    private func voiceTurn(_ calls: [Realtime.Call]) {
        if calls.isEmpty {
            //  只是说了句话，没有新要求：小羽要是被按住了就放开
            endSteer()
            return
        }
        for call in calls {
            Journal.note("实时语音：调用 \(call.name)")
            switch call.name {
            case "operate":
                let request = ((call.arguments["request"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                guard !request.isEmpty else {
                    realtime.toolOutput(call.id, "没有收到要做的事。")
                    continue
                }
                if busy {
                    //  手上有事：这句是插话，转给正在做的那件事
                    steering = false
                    link.send(["type": "utterance", "text": request, "app": targetApp, "onDevice": false])
                    realtime.toolOutput(call.id, "已经转告，正在按新的要求继续做。现在不用多说，等结果。")
                } else {
                    let front = NSWorkspace.shared.frontmostApplication
                    targetApp = front?.bundleIdentifier ?? front?.localizedName ?? ""
                    //  钥匙串在最前面时叫她做事：先把它收起来（后台会等它让开，再看是哪个应用）
                    tuckVault()
                    saidSoFar = []
                    pendingCall = call.id
                    let named = ((call.arguments["title"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                    taskTitle = String((named.isEmpty ? request : named).prefix(18))
                    link.send(["type": "utterance", "text": request, "app": targetApp, "onDevice": false])
                }
            case "press_keys", "type_text":
                //  不看屏幕的快速通道：直接交给小羽按
                if tuckVault() {
                    //  按键、打字不看屏幕：钥匙串在最前面时不往里按，收起来并告诉她没做
                    realtime.toolOutput(call.id, "没有做：钥匙串在最前面，小羽不操作它。已把它收到后台，请用户再说一遍。")
                    return
                }
                let front = NSWorkspace.shared.frontmostApplication
                var message: [String: Any] = ["type": "direct", "call": call.id,
                                              "app": front?.bundleIdentifier ?? front?.localizedName ?? ""]
                if call.name == "press_keys" { message["keys"] = (call.arguments["keys"] as? [String]) ?? [] }
                else { message["text"] = (call.arguments["text"] as? String) ?? "" }
                lastVoice = Date()
                link.send(message)
            case "stop_work":
                let working = busy
                if working { link.send(["type": "stop"]) }
                wantsFollowUp = false
                realtime.toolOutput(call.id, working ? "已经叫停。" : "现在没有正在做的事。")
            default:
                realtime.toolOutput(call.id, "没有这个工具。")
            }
        }
    }

    private func stopEars() {
        dictation.cancel()
        recorder.cancel()
    }

    /// 云端识别：录音录完了，把文件交给小羽去转文字。
    private func recorded(_ url: URL?, _ seconds: Double) {
        Journal.note(String(format: "录音结束：%.1f 秒，最大音量 %.0f dBFS（门槛 %.0f），\(heardSomething ? "有人声" : "没有人声")", seconds, loudest, voiceLevel))
        guard listening else {
            if let url { try? FileManager.default.removeItem(at: url) }
            return
        }
        stopEndpointing()
        listening = false
        card.endInput()
        refreshStop()
        guard let url, heardSomething else {
            //  没人声的录音不往外发：既白花钱，也没必要让它离开这台电脑
            if let url { try? FileManager.default.removeItem(at: url) }
            endSteer()
            card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("没听到声音。点一下 \(talk.label) 再说一次。", "I didn't hear anything. Press \(talk.label) and say it again."), linger: 4)
            return
        }
        saidSoFar = []
        steering = false
        card.show(busy ? L.t("你插话", "You interrupted") : L.t("你说", "You said"), L.t("（识别中…）", "(recognizing…)"))
        link.send(["type": "audio", "path": url.path, "app": targetApp, "language": Dictation.locale().languageCode ?? "zh"])
    }

    /// 把一句话（说的或打的）交给小羽。
    private func deliver(_ text: String, onDevice: Bool) {
        saidSoFar = []
        steering = false
        if !busy { taskTitle = String(text.prefix(18)) }
        card.show(busy ? L.t("你插话", "You interrupted") : L.t("你说", "You said"), text)
        link.send(["type": "utterance", "text": text, "app": targetApp, "onDevice": onDevice])
        refreshStop()
    }

    /// 不说了也不打了：收起来，麦克风关掉，键盘还给原来的应用。
    private func cancelInput() {
        Journal.note("取消输入")
        stopEndpointing()
        if listening { stopEars() }
        listening = false
        composing = false
        card.endInput()
        //  小羽还在干活就别把卡片收了：它的进展还要显示
        if !busy { card.hide() }
        endSteer()
        refreshStop()
    }

    /// 插话没说成（取消、没声音、出错）：让小羽接着干原来的。
    private func endSteer() {
        guard steering else { return }
        steering = false
        link.send(["type": "release"])
        Journal.note("插话作罢：小羽接着干")
    }

    private func refreshStop() {
        card.stoppable = listening || composing || busy || realtime.active || connectingVoice
        card.typable = realtime.active && !voiceTyping
        card.metering = realtime.active
    }

    // MARK: 来自 Python

    private func handle(_ message: [String: Any]) {
        let text = (message["text"] as? String) ?? ""
        Journal.note("收到 \((message["type"] as? String) ?? "?")\((message["kind"] as? String).map { "（\($0)）" } ?? "")")
        switch message["type"] as? String {
        case "realtime":
            //  小羽签发的短期凭证到了（或签发失败）
            guard connectingVoice else { return }
            connectingVoice = false
            guard let secret = message["secret"] as? String, !secret.isEmpty else {
                readyTimeout?.invalidate()
                HotKeys.shared.unregister(id: wakeEscapeID)
                wake.finish(animated: true)
                card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("实时语音起不来：\(text)", "Realtime voice couldn't start: \(text)"), linger: 10)
                refreshStop()
                return
            }
            voiceIsReady = false
            Journal.note("唤醒：凭证到了，开始连云端、起麦克风（按键后 \(Int(Date().timeIntervalSince(wakePressedAt) * 1000)) 毫秒）")
            voice.hush()
            voice.muted = true
            lastVoice = Date()
            realtime.start(secret: secret, model: (message["model"] as? String) ?? realtimeModel,
                           session: message["session"] as? [String: Any])
            voiceSince = Date()
            guard realtime.active else { refreshStop(); return }
            Journal.note("实时语音：开始")
            card.resting = L.t("在听", "Listening")
            stage.pinned = true
            idleTimer?.invalidate()
            idleTimer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
                guard let self, self.realtime.active, !self.busy else { return }
                if Date().timeIntervalSince(self.lastVoice) > self.idleSeconds {
                    self.endRealtime(L.t("\(Int(self.idleSeconds)) 秒没人说话，已停止收听。", "No one spoke for \(Int(self.idleSeconds)) seconds; stopped listening."))
                }
            }
            refreshStop()
        case "heard":
            //  云端识别的结果
            Journal.note("云端识别结果：\(text.count) 个字")
            if text.isEmpty { card.show(L.t("羽瞳", "Xiaoyu Live"), L.t("没听清。点一下 \(talk.label) 再说一次。", "I didn't catch that. Press \(talk.label) and say it again."), linger: 4) } else { card.show(L.t("你说", "You said"), text) }
        case "ready":
            let act = (message["act"] as? Bool) ?? false
            cloudName = (message["asr"] as? String) ?? "system"
            cloud = cloudName != "system"
            realtimeModel = (message["realtime"] as? String) ?? ""
            if !realtimeModel.isEmpty { Journal.note("对话方式：实时语音 \(realtimeModel)") }
            //  把用户上次的选择告诉刚连上的后台，并把标志亮出来（或不亮）
            link.send(["type": "watch", "on": WatchBadge.on])
            watchReady = true
            if WatchBadge.on { badge.show(true) } else { badge.hide() }
            Journal.note(message["screen_activity"] as? Bool == true ? "读屏指示：已连接" : "读屏指示：后台不支持")
            Journal.note("语音识别：\(cloud ? "云端 \(cloudName)" : "系统听写")")
            card.show(L.t("羽瞳已就绪", "Xiaoyu Live is ready"), (realtimeModel.isEmpty ? L.t("轻点 \(talk.label) 说话，说完自动提交；也可以按住说。", "Tap \(talk.label) to talk — it's sent when you pause; or hold to talk.") : L.t("点一下 \(talk.label) 开始对话，直接说，随时可以打断；再点一下结束。", "Press \(talk.label) to start, then just talk — interrupt any time. Press again to end.")) + (act ? "" : L.t("（演练模式：只告诉你它打算做什么，不动手）", " (Rehearsal mode: it only tells you what it would do.)")), linger: 5)
        case "watch":
            setWatch((message["on"] as? Bool) ?? false, fromBackend: true)
        case "screen_activity":
            if watchReady && WatchBadge.on { badge.looking(message["value"] as? Bool == true) }
        case "busy":
            setBusy((message["value"] as? Bool) ?? false)
        case "direct_done":
            //  快速通道按完了：成了不让它开口，没成才让它说
            let ok = (message["ok"] as? Bool) ?? false
            if let call = message["call"] as? String, realtime.active {
                realtime.toolOutput(call, text, respond: !ok)
            }
        case "nudge":
            stage.nudge((message["direction"] as? String) ?? "down")
        case "pulse":
            stage.pulse()
        case "pointer":
            if let x = message["x"] as? Double, let y = message["y"] as? Double { stage.point(x, y) }
        case "mark":
            if let x = message["x"] as? Double, let y = message["y"] as? Double { stage.mark(x, y, text) }
        case "draw":
            if let x1 = message["x1"] as? Double, let y1 = message["y1"] as? Double,
               let x2 = message["x2"] as? Double, let y2 = message["y2"] as? Double {
                stage.draw((message["shape"] as? String) ?? "box", x1, y1, x2, y2, text)
            }
        case "usage":
            Usage.add(requests: (message["requests"] as? Int) ?? 0)
            usageItem?.title = Usage.summary
        case "status":
            //  干活时只留一枚写着任务名的小标；小羽说过的话才展开显示
            if saidSoFar.isEmpty { card.show(taskTitle.isEmpty ? L.t("小羽在做", "Xiaoyu is working") : taskTitle, "") }
            else { card.show(taskTitle.isEmpty ? L.t("小羽", "Xiaoyu") : taskTitle, saidSoFar.joined(separator: "\n")) }
        case "say":
            saidSoFar.append(text)
            card.show(L.t("小羽", "Xiaoyu"), saidSoFar.joined(separator: "\n"))
            voice.speak(text)
        case "confirmed":
            let allowed = (message["allow"] as? Bool) ?? false
            card.settled()
            endSteer()
            card.show(allowed ? L.t("继续", "Continuing") : L.t("已取消", "Cancelled"), allowed ? L.t("好，接着做。", "OK, carrying on.") : L.t("这一步没有执行。", "This step was not done."), linger: allowed ? 0 : 4)
        case "confirm":
            //  先给人看一眼，几秒里没人拦就继续（defaults write app.xiaoyu.live confirmSeconds 0 改回必须点）。
            //  花钱的事不倒数，一定要点
            let wait = (UserDefaults.standard.object(forKey: "confirmSeconds") as? Int) ?? 6
            let money = ["付款", "支付", "购买", "下单", "转账", "充值", "pay", "purchase", "buy", "checkout"]
                .contains { text.lowercased().contains($0) }
            //  头一次让它碰一个应用这类事（hold）也不倒数
            let hold = (message["hold"] as? Bool) ?? false
            let spoken = (message["spoken"] as? Bool) ?? !hold
            let asks = (message["voice"] as? String) ?? ""
            let seconds = (money || hold) ? 0 : min(30, max(0, wait))
            //  倒数写在按钮上（「执行（6）」），正文里不再占一行
            card.show(seconds > 0 ? L.t("不拦就继续", "Continues unless you stop it") : L.t("等你回答", "Waiting for your answer"), text, asking: true, proceedAfter: seconds)
            let must = (money || hold) && !(hold && spoken)
            let ask = asks.isEmpty ? L.t("这一步要你同意。", "This step needs your OK.") : asks
            if realtime.active { realtime.say(must ? L.t("这一步需要你在屏幕上点一下确认。", "Please confirm this step by clicking on screen.") : ask + L.t("说可以，或者点一下。", " Say yes, or click.")) }
            else { voice.speak(must ? L.t("这一步要你点头，请看屏幕。", "This step needs your OK. Please look at the screen.") : ask + L.t("说可以，或者点一下。", " Say yes, or click.")) }
        case "finish":
            let kind = (message["kind"] as? String) ?? "done"
            let heading = ["done": L.t("做完了", "Done"), "ask": L.t("小羽问你", "Xiaoyu asks"), "stopped": L.t("已停止", "Stopped"), "user_active": L.t("先停下", "Paused"),
                           "rounds": L.t("没做完", "Not finished"), "error": L.t("出错了", "Something went wrong")][kind] ?? L.t("小羽", "Xiaoyu")
            card.show(heading, text.isEmpty ? L.t("（没有更多说明）", "(no further details)") : text, linger: kind == "ask" ? 30 : 10)
            //  自己按停的不用再念一遍"已停止"
            if kind != "stopped" { voice.speak(text) }
            if realtime.active, let call = pendingCall {
                //  把结果交回给实时语音模型，由它说给用户听
                pendingCall = nil
                lastVoice = Date()
                realtime.toolOutput(call, "[\(kind)] \(text.isEmpty ? "（没有更多说明）" : text)")
            }
            //  做完了或在问你：连续对话下接着听。停掉的、出错的、你正在用电脑的，不接
            wantsFollowUp = kind == "done" || kind == "ask"
            if !voice.speaking {
                //  没开朗读（或没有可念的）：等 busy 落下再听
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in self?.maybeListenAgain() }
            }
        default:
            break
        }
    }

    /// 干活期间才占用 Esc：平时不该吞掉用户的 Esc。
    private func setBusy(_ value: Bool) {
        guard busy != value else { return }
        busy = value
        if !value { steering = false }
        if value { stage.clearMarks() }
        else {
            //  做完了：光标再留一会儿，让人看清最后点的是哪里
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in if self?.busy == false { self?.stage.hideCursor() } }
        }
        card.resting = value ? (taskTitle.isEmpty ? L.t("小羽在做", "Xiaoyu is working") : taskTitle) : (realtime.active ? L.t("在听", "Listening") : nil)
        refreshStop()
        if value {
            HotKeys.shared.register(id: escapeID, key: kVK_Escape, modifiers: 0) { [weak self] pressed in
                guard pressed, let self else { return }
                let now = Date()
                if now.timeIntervalSince(self.lastEscape) < 1.0 {
                    self.lastEscape = .distantPast
                    self.link.send(["type": "stop"])
                    self.voice.hush()
                    self.wantsFollowUp = false
                    self.card.show(L.t("已停止", "Stopped"), L.t("两次 Esc：正在停下。", "Esc twice: stopping."), linger: 4)
                } else {
                    self.lastEscape = now
                }
            }
        } else {
            HotKeys.shared.unregister(id: escapeID)
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
