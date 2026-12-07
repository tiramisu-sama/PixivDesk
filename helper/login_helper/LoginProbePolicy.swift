// helper/login_helper/LoginProbePolicy.swift — 登录探测时机纯逻辑
// 把「何时探活 / 何时重试 / 何时兜底 / 哪个回调还有效」收进纯状态机 LoginProbeMachine：
// 输入事件 + 调用方提供的单调时钟，输出动作。不碰 WKWebView，便于 swiftc 断言式单测。
// 成功判定依据不在这里：仍由 main.swift 的页面内 fetch 与 Python 侧 whoami 决定。
import Foundation

/// 探测触发来源：主框架 didCommit（首绘后立即探）或 didFinish（兜底）。
enum ProbeTrigger: String {
    case commit
    case finish
}

/// 一次探测的结果（只区分成功 / 明确未登录 / JS 报错）。
enum ProbeOutcome: Equatable {
    case yes
    case no
    case error
}

/// 状态机输入事件：main.swift 把 WK 回调转成事件。
enum ProbeEvent {
    case navigationStarted
    case committed(onHome: Bool)
    case finished(onHome: Bool)
    case timerFired(gen: Int, onHome: Bool)
    case probeResult(gen: Int, outcome: ProbeOutcome, onHome: Bool)
    case cookieResult(gen: Int, onHome: Bool)
    case loadFailed(domain: String, code: Int)
}

/// 状态机输出动作：main.swift 逐项执行。
enum ProbeEffect: Equatable {
    case startProbe(gen: Int, trigger: ProbeTrigger)
    case schedule(gen: Int, after: TimeInterval, trigger: ProbeTrigger)
    case cancelTimer
    case extractCookie(gen: Int)
    case acceptCookie  // 当前代的 cookie 结果有效，main 照原逻辑 finish
    case showLoadError
}

enum LoginProbePolicy {
    /// 两次探测之间的最小间隔；比旧版 2.0s 短，避免 didCommit 刚探完就挡掉 didFinish。
    static let minimumInterval: TimeInterval = 0.5
    /// commit 触发且失败后的重试延迟。
    static let retryDelay: TimeInterval = 1.0
    /// commit 触发失败后的最大重试次数。
    static let maxRetries = 5

    /// 只有主框架停在 https://www.pixiv.net 才探活。
    static func isPixivHome(scheme: String?, host: String?) -> Bool {
        guard let s = scheme?.lowercased(), let h = host?.lowercased() else { return false }
        return s == "https" && h == "www.pixiv.net"
    }

    /// 只忽略这两种取消类失败；domain 和 code 必须同时匹配。
    static func isIgnorableLoadError(domain: String, code: Int) -> Bool {
        if domain == NSURLErrorDomain && code == NSURLErrorCancelled { return true }
        return domain == "WebKitErrorDomain" && code == 102
    }
}

/// 探测调度状态机。所有异步回调都带发起时的代次 gen；代际不一致的回调一律丢弃。
/// 时间一律由调用方传入（main.swift 用 ProcessInfo.processInfo.systemUptime 单调时钟）。
struct LoginProbeMachine {
    private(set) var generation = 0
    private(set) var busy = false  // 从 JS 探测开始，一直持续到 cookie 提取结果处理完
    private(set) var timerTrigger: ProbeTrigger?  // 非 nil 表示本代有一个挂起的计时器
    private(set) var retriesLeft = LoginProbePolicy.maxRetries
    private(set) var finishPending = false
    private(set) var finishConsumed = false
    private(set) var lastProbeAt: TimeInterval?  // 跨代保留，作为全局节流
    private(set) var done = false

    mutating func handle(_ event: ProbeEvent, now: TimeInterval) -> [ProbeEffect] {
        if done { return [] }
        switch event {
        case .navigationStarted:
            generation += 1
            busy = false
            retriesLeft = LoginProbePolicy.maxRetries
            finishPending = false
            finishConsumed = false
            // 不重置 lastProbeAt：节流跨代保留。
            if timerTrigger != nil {
                timerTrigger = nil
                return [.cancelTimer]
            }
            return []
        case .committed(let onHome):
            guard onHome, !busy, timerTrigger == nil else { return [] }
            return request(.commit, now: now)
        case .finished(let onHome):
            guard onHome, !finishConsumed else { return [] }
            if busy || timerTrigger != nil {
                // 不取消计时器、不消耗重试预算：空闲后按节流补一次兜底。
                finishPending = true
                return []
            }
            finishConsumed = true
            return request(.finish, now: now)
        case let .timerFired(gen, onHome):
            guard gen == generation, let trigger = timerTrigger else { return [] }
            timerTrigger = nil
            guard onHome else { return [] }
            return begin(trigger, now: now)
        case let .probeResult(gen, outcome, onHome):
            // 旧代回调：丢弃，不改动任何状态。
            guard gen == generation else { return [] }
            busy = false
            // 离站（含 didStart 尚未送达的窗口期）：任何结果都丢弃，yes 也不取 Cookie。
            // 此路径只允许改 busy，其余状态与动作一律不碰。
            guard onHome else { return [] }
            if outcome == .yes {
                // 探测状态一直持续到 cookie 提取结束。
                busy = true
                return [.extractCookie(gen: gen)]
            }
            if finishPending {
                finishPending = false
                finishConsumed = true
                return request(.finish, now: now)
            }
            if retriesLeft > 0 {
                retriesLeft -= 1
                timerTrigger = .commit
                return [.schedule(gen: generation, after: LoginProbePolicy.retryDelay, trigger: .commit)]
            }
            return []  // 预算耗尽：停止探测
        case let .cookieResult(gen, onHome):
            guard gen == generation else { return [] }
            // 离站：不置 done，不 acceptCookie；同样只改 busy。
            guard onHome else { busy = false; return [] }
            done = true
            return [.acceptCookie]
        case let .loadFailed(domain, code):
            if LoginProbePolicy.isIgnorableLoadError(domain: domain, code: code) { return [] }
            // 真正的加载失败：作废本代所有挂起任务，并复位重试/兜底状态（与 navigationStarted 对称）。
            generation += 1
            busy = false
            finishPending = false
            finishConsumed = false
            retriesLeft = LoginProbePolicy.maxRetries
            if timerTrigger != nil {
                timerTrigger = nil
                return [.cancelTimer, .showLoadError]
            }
            return [.showLoadError]
        }
    }

    /// 发起一次探测请求：受全局最小间隔节流，不足则安排延迟。
    private mutating func request(_ trigger: ProbeTrigger, now: TimeInterval) -> [ProbeEffect] {
        if let last = lastProbeAt, now - last < LoginProbePolicy.minimumInterval {
            timerTrigger = trigger
            let delay = last + LoginProbePolicy.minimumInterval - now
            return [.schedule(gen: generation, after: delay, trigger: trigger)]
        }
        return begin(trigger, now: now)
    }

    /// 立即开始探测。
    /// 只要 finishPending 为真就消费它：在 didFinish 之后才开始的探测，本身就是对已加载完成页面的探测。
    private mutating func begin(_ trigger: ProbeTrigger, now: TimeInterval) -> [ProbeEffect] {
        busy = true
        lastProbeAt = now
        timerTrigger = nil
        if finishPending {
            finishPending = false
            finishConsumed = true
        }
        return [.startProbe(gen: generation, trigger: trigger)]
    }
}

// 已知取舍：主页上发起的新 provisional 导航若以 -999 / 102 收场（被另一次导航顶替或因策略取消），
// 这一代在 navigationStarted 时已经作废，而旧页面仍在屏幕上，此时不会再自动探测，
// 直到下一次 commit 或 finish。出现概率低且用户下一次操作即可恢复；恢复旧代需追踪
// WKNavigation 对象，复杂度不划算，本轮不处理。
// 另一类同类取舍：URL 已离站但 didStart 未送达时，探测 / 取 Cookie 结果被 onHome 丢弃；
// 若随后 didStart 也未送达（导航在送达前被取消），本代进入空闲，窗口不会关闭也不会误报成功，
// 同样等下一次 commit 或 finish 恢复。概率很低，不做额外补偿。
