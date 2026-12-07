// helper/login_helper/tests/main.swift — CookieSelection 纯逻辑单测（断言式 harness，无 XCTest 依赖）
// 运行：packaging/test_login_helper.sh。全部使用合成 Cookie：不触网、不碰 WKWebView、不读真实存储。
// 输出只含合成测试值；「不得输出 Cookie 值」红线约束的是正式 helper（main.swift），与本测试二进制无关。
import Foundation

var passed = 0
var failed = 0

func report(_ ok: Bool, _ name: String, _ detail: @autoclosure () -> String = "") {
    if ok { passed += 1; print("ok   - \(name)") }
    else { failed += 1; print("FAIL - \(name)：\(detail())") }
}

func describe(_ r: CookieSelection) -> String {
    switch r {
    case .ok(let v): return "ok(\(v))"
    case .noCookie: return "no_cookie"
    case .ambiguousCookie: return "ambiguous_cookie"
    case .invalidCookie: return "invalid_cookie"
    }
}

// 固定「现在」，过期判定不依赖墙钟。
let now = Date(timeIntervalSince1970: 1_800_000_000)
let past = now.addingTimeInterval(-3600)
let future = now.addingTimeInterval(3600)

func cookie(_ value: String, domain: String, name: String = "PHPSESSID",
            expires: Date? = nil, path: String = "/") -> HTTPCookie {
    var props: [HTTPCookiePropertyKey: Any] = [.name: name, .value: value, .domain: domain, .path: path]
    if let expires = expires { props[.expires] = expires }
    guard let c = HTTPCookie(properties: props) else {
        fatalError("测试 Cookie 构造失败：name=\(name) domain=\(domain)")
    }
    return c
}

func expectSelection(_ cookies: [HTTPCookie], _ expected: CookieSelection, _ name: String) {
    let actual = selectLoginCookie(cookies, now: now)
    report(describe(actual) == describe(expected), name,
           "期望 \(describe(expected))，实际 \(describe(actual))")
}

func expectValid(_ value: String, _ expected: Bool, _ name: String) {
    report(isValidCookieValue(value) == expected, name, "期望 \(expected)")
}

// ---- selectLoginCookie：命中与按值去重 ----
expectSelection([], .noCookie, "空集 → no_cookie")
expectSelection([cookie("v1", domain: "pixiv.net")], .ok("PHPSESSID=v1"), "单值 bare 域 → ok")
expectSelection([cookie("v1", domain: "www.pixiv.net")], .ok("PHPSESSID=v1"), "单值 www 域 → ok")
expectSelection([cookie("v1", domain: "pixiv.net"), cookie("v1", domain: "www.pixiv.net")],
                .ok("PHPSESSID=v1"), "双域同值按值去重 → ok")
expectSelection([cookie("v1", domain: ".pixiv.net"), cookie("v1", domain: ".www.pixiv.net")],
                .ok("PHPSESSID=v1"), "前导点域同值去重 → ok")
expectSelection([cookie("v1", domain: "www.pixiv.net", path: "/"),
                 cookie("v1", domain: "www.pixiv.net", path: "/ajax")],
                .ok("PHPSESSID=v1"), "同域不同 path 同值去重 → ok")

// ---- 多值收窄（bare 域优先）----
expectSelection([cookie("A", domain: "pixiv.net"), cookie("B", domain: "www.pixiv.net")],
                .ok("PHPSESSID=A"), "多值收窄到 bare 域 → ok(A)")
expectSelection([cookie("B", domain: "www.pixiv.net"), cookie("A", domain: "pixiv.net")],
                .ok("PHPSESSID=A"), "收窄与输入顺序无关 → ok(A)")
expectSelection([cookie("A", domain: "www.pixiv.net", path: "/"),
                 cookie("B", domain: "www.pixiv.net", path: "/ajax")],
                .noCookie, "双 www 异值收窄为空 → no_cookie（非 ambiguous）")
expectSelection([cookie("A", domain: "pixiv.net", path: "/"),
                 cookie("B", domain: "pixiv.net", path: "/ajax")],
                .ambiguousCookie, "双 bare 异值收窄后仍多值 → ambiguous_cookie")
expectSelection([cookie("A", domain: "pixiv.net"), cookie("B", domain: "www.pixiv.net"),
                 cookie("C", domain: "www.pixiv.net", path: "/x")],
                .ok("PHPSESSID=A"), "三值收窄到唯一 bare → ok(A)")

// ---- 过期过滤 ----
expectSelection([cookie("v1", domain: "pixiv.net", expires: past)], .noCookie, "已过期 → no_cookie")
expectSelection([cookie("v1", domain: "pixiv.net", expires: now)], .noCookie, "expires==now 边界视为过期 → no_cookie")
expectSelection([cookie("v1", domain: "pixiv.net", expires: future)], .ok("PHPSESSID=v1"), "未过期 → ok")
expectSelection([cookie("v1", domain: "pixiv.net")], .ok("PHPSESSID=v1"), "session cookie（无 expires）→ ok")
expectSelection([cookie("A", domain: "pixiv.net", expires: past), cookie("B", domain: "www.pixiv.net")],
                .ok("PHPSESSID=B"), "过期先过滤：仅剩 www 单值 → ok(B)")
expectSelection([cookie("A", domain: "pixiv.net"),
                 cookie("B", domain: "pixiv.net", expires: past, path: "/x"),
                 cookie("C", domain: "www.pixiv.net")],
                .ok("PHPSESSID=A"), "过期先过滤再收窄 → ok(A)")

// ---- 名字精确匹配与域白名单 ----
expectSelection([cookie("v1", domain: "pixiv.net", name: "phpsessid")], .noCookie, "名字大小写敏感：phpsessid 不命中")
expectSelection([cookie("v1", domain: "pixiv.net", name: "device_token")], .noCookie, "错名不命中")
expectSelection([cookie("v1", domain: "accounts.pixiv.net")], .noCookie, "accounts 子域不在白名单")
expectSelection([cookie("v1", domain: "evil.pixiv.net")], .noCookie, "其他子域不在白名单")
expectSelection([cookie("v1", domain: "pixiv.net.evil.com")], .noCookie, "后缀伪装域不命中")
expectSelection([cookie("v1", domain: "notpixiv.net")], .noCookie, "近似域不命中")
expectSelection([cookie("v1", domain: "WWW.PIXIV.NET")], .ok("PHPSESSID=v1"), "域大小写不敏感 → ok")
expectSelection([cookie("v1", domain: ".pixiv.net.")], .ok("PHPSESSID=v1"), "前后导点均被修剪 → ok")
expectSelection([cookie("A", domain: ".PIXIV.NET"), cookie("B", domain: "www.pixiv.net")],
                .ok("PHPSESSID=A"), "收窄的 bare 比较大小写不敏感 → ok(A)")
expectSelection([cookie("v1", domain: "pixiv.net"), cookie("x", domain: "evil.com", name: "OTHER")],
                .ok("PHPSESSID=v1"), "无关 Cookie 被忽略")

// ---- 非法值走 invalid_cookie ----
expectSelection([cookie("a;b", domain: "pixiv.net")], .invalidCookie, "值含分号 → invalid_cookie")
expectSelection([cookie("a b", domain: "pixiv.net")], .invalidCookie, "值含空格 → invalid_cookie")
expectSelection([cookie("", domain: "pixiv.net")], .invalidCookie, "空值 → invalid_cookie")

// ---- isValidCookieValue（RFC 6265 cookie-octet）----
expectValid("abc123_-.", true, "常见合法值")
expectValid("!", true, "0x21 下边界合法")
expectValid("~", true, "0x7E 上边界合法")
expectValid("", false, "空串非法")
expectValid(String(repeating: "a", count: 4096), true, "4096 字节上边界合法")
expectValid(String(repeating: "a", count: 4097), false, "4097 字节超长非法")
expectValid("a;b", false, "分号非法")
expectValid("a,b", false, "逗号非法")
expectValid("a\"b", false, "双引号非法")
expectValid("a\\b", false, "反斜杠非法")
expectValid("a b", false, "空格 0x20 非法")
expectValid("a\tb", false, "制表符非法")
expectValid("a\nb", false, "换行非法")
expectValid("a\u{7F}b", false, "DEL 0x7F 非法")
expectValid("a\u{00}b", false, "NUL 非法")
expectValid("é", false, "非 ASCII 非法")

// ---- bareDomain ----
report(bareDomain(cookie("v", domain: ".pixiv.net")) == "pixiv.net", "bareDomain 去前导点")
report(bareDomain(cookie("v", domain: "WWW.Pixiv.Net")) == "www.pixiv.net", "bareDomain 小写化")

// ---- LoginProbeMachine ----

func describe(_ effects: [ProbeEffect]) -> String {
    "[" + effects.map { e in
        switch e {
        case let .startProbe(g, t): return "startProbe(\(g),\(t.rawValue))"
        case let .schedule(g, d, t): return String(format: "schedule(%d,%.3f,%@)", g, d, t.rawValue)
        case .cancelTimer: return "cancelTimer"
        case let .extractCookie(g): return "extractCookie(\(g))"
        case .acceptCookie: return "acceptCookie"
        case .showLoadError: return "showLoadError"
        }
    }.joined(separator: ",") + "]"
}

/// schedule 的延迟用容差比较，其余动作严格相等。
func same(_ a: [ProbeEffect], _ b: [ProbeEffect]) -> Bool {
    guard a.count == b.count else { return false }
    for (x, y) in zip(a, b) {
        switch (x, y) {
        case let (.startProbe(g1, t1), .startProbe(g2, t2)):
            if g1 != g2 || t1 != t2 { return false }
        case let (.schedule(g1, d1, t1), .schedule(g2, d2, t2)):
            if g1 != g2 || t1 != t2 || abs(d1 - d2) >= 1e-9 { return false }
        case let (.extractCookie(g1), .extractCookie(g2)):
            if g1 != g2 { return false }
        case (.cancelTimer, .cancelTimer), (.acceptCookie, .acceptCookie), (.showLoadError, .showLoadError):
            break
        default:
            return false
        }
    }
    return true
}

func step(_ m: inout LoginProbeMachine, _ e: ProbeEvent, at t: Double,
          _ expected: [ProbeEffect], _ name: String) {
    let actual = m.handle(e, now: t)
    report(same(actual, expected), name, "期望 \(describe(expected))，实际 \(describe(actual))")
}

/// 驱动一代到重试预算耗尽；返回机器与最后一次探测开始时刻（= lastProbeAt）。
func exhaustedMachine() -> (LoginProbeMachine, TimeInterval) {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0)
    var clock = 0.1
    while true {
        let before = m.retriesLeft
        _ = m.handle(.probeResult(gen: 1, outcome: .no, onHome: true), now: clock)
        if before == 0 { break }
        clock += 1.0
        _ = m.handle(.timerFired(gen: 1, onHome: true), now: clock)
    }
    return (m, clock)
}

// 主机白名单
report(LoginProbePolicy.isPixivHome(scheme: "https", host: "www.pixiv.net"), "https + www.pixiv.net 命中")
report(LoginProbePolicy.isPixivHome(scheme: "HTTPS", host: "WWW.Pixiv.Net"), "协议与主机大小写不敏感")
report(!LoginProbePolicy.isPixivHome(scheme: "http", host: "www.pixiv.net"), "http 不命中")
report(!LoginProbePolicy.isPixivHome(scheme: "https", host: "accounts.pixiv.net"), "accounts 子域不命中")
report(!LoginProbePolicy.isPixivHome(scheme: "https", host: "pixiv.net"), "裸域不命中")
report(!LoginProbePolicy.isPixivHome(scheme: nil, host: nil), "nil 不命中")

// 可忽略的加载失败
report(LoginProbePolicy.isIgnorableLoadError(domain: NSURLErrorDomain, code: NSURLErrorCancelled),
       "忽略 (NSURLErrorDomain, -999)")
report(LoginProbePolicy.isIgnorableLoadError(domain: "WebKitErrorDomain", code: 102),
       "忽略 (WebKitErrorDomain, 102)")
report(!LoginProbePolicy.isIgnorableLoadError(domain: "WebKitErrorDomain", code: -999),
       "交叉组合不忽略（WebKit, -999）")
report(!LoginProbePolicy.isIgnorableLoadError(domain: NSURLErrorDomain, code: 102),
       "交叉组合不忽略（NSURL, 102）")

// S1：旧探测 / 旧 cookie 提取跨越导航，结果被丢弃
do {
    var m = LoginProbeMachine()
    step(&m, .navigationStarted, at: 0, [], "S1a 新导航 gen=1")
    report(m.generation == 1, "S1a generation 递增到 1")
    step(&m, .committed(onHome: true), at: 0.1, [.startProbe(gen: 1, trigger: .commit)], "S1a commit 首探")
    step(&m, .navigationStarted, at: 0.2, [], "S1a 再次导航开出新代")
    step(&m, .probeResult(gen: 1, outcome: .yes, onHome: true), at: 0.3, [], "S1a 旧代 yes 回调丢弃")
    report(!m.busy && !m.done, "S1a 旧代回调不改状态")
}
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    step(&m, .probeResult(gen: 1, outcome: .yes, onHome: true), at: 0.1,
         [.extractCookie(gen: 1)], "S1b yes → 提取 Cookie")
    report(m.busy, "S1b 提取期间保持 busy")
    step(&m, .navigationStarted, at: 0.2, [], "S1b 导航顶替旧代")
    step(&m, .cookieResult(gen: 1, onHome: true), at: 0.3, [], "S1b 旧代 cookie 结果丢弃")
    report(!m.done, "S1b 旧代 cookieResult 不标记完成")
}
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0)
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: true), at: 0.1,
         [.schedule(gen: 1, after: 1.0, trigger: .commit)], "S1c 失败排程重试")
    step(&m, .navigationStarted, at: 0.2, [.cancelTimer], "S1c 新导航取消计时器")
    step(&m, .timerFired(gen: 1, onHome: true), at: 1.2, [], "S1c 旧代计时器到点丢弃")
}

// S2：同 host 切换，新代际不被旧探测占用
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    step(&m, .committed(onHome: true), at: 0.1, [.startProbe(gen: 1, trigger: .commit)], "S2 第 1 代 commit 首探")
    step(&m, .navigationStarted, at: 0.2, [], "S2 同 host 切换 → gen=2")
    step(&m, .committed(onHome: true), at: 0.3,
         [.schedule(gen: 2, after: 0.3, trigger: .commit)], "S2 新代不被旧 busy 占用")
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: true), at: 0.35, [], "S2 旧代 no 丢弃")
    report(m.retriesLeft == 5, "S2 旧代结果不消耗新一代重试预算")
    step(&m, .timerFired(gen: 2, onHome: true), at: 0.6,
         [.startProbe(gen: 2, trigger: .commit)], "S2 新代补探")
}

// S3：commit 探测为 no，稍后 didFinish，重试预算保留
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    step(&m, .committed(onHome: true), at: 0, [.startProbe(gen: 1, trigger: .commit)], "S3 commit 首探")
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: true), at: 0.05,
         [.schedule(gen: 1, after: 1.0, trigger: .commit)], "S3 首探失败排程重试")
    report(m.retriesLeft == 4, "S3 重试预算 5→4")
    step(&m, .finished(onHome: true), at: 0.1, [], "S3 didFinish 不取消重试计时器")
    report(m.finishPending && m.timerTrigger == ProbeTrigger.commit, "S3 finishPending 保留计时器")
    step(&m, .timerFired(gen: 1, onHome: true), at: 1.05,
         [.startProbe(gen: 1, trigger: .commit)], "S3 重试照常进行")
    report(!m.finishPending && m.finishConsumed, "S3 didFinish 之后开始的探测消费兜底")
    var clock = 1.1
    var starts = 2
    while true {
        let before = m.retriesLeft
        let fx = m.handle(.probeResult(gen: 1, outcome: .no, onHome: true), now: clock)
        if before == 0 {
            report(fx.isEmpty, "S3 预算耗尽返回空", "实际 \(describe(fx))")
            break
        }
        report(same(fx, [.schedule(gen: 1, after: 1.0, trigger: .commit)]),
               "S3 重试链继续排程", "实际 \(describe(fx))")
        clock += 1.0
        _ = m.handle(.timerFired(gen: 1, onHome: true), now: clock)
        starts += 1
    }
    report(starts == 6, "S3 每代恰好 6 次 startProbe", "实际 \(starts)")
    step(&m, .finished(onHome: true), at: clock + 0.1, [], "S3 兜底已消费 → 再 finished 为空")
}

// S3b：didFinish 到达时第一次探测仍在进行中
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    step(&m, .committed(onHome: true), at: 0, [.startProbe(gen: 1, trigger: .commit)], "S3b commit 首探进行中")
    step(&m, .finished(onHome: true), at: 0.1, [], "S3b 探测中 didFinish 只登记")
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: true), at: 0.2,
         [.schedule(gen: 1, after: 0.3, trigger: .finish)], "S3b 空闲后按节流补 finish 兜底")
    report(m.retriesLeft == 5, "S3b 兜底不消耗重试预算")
    step(&m, .timerFired(gen: 1, onHome: true), at: 0.5,
         [.startProbe(gen: 1, trigger: .finish)], "S3b 兜底探测发出")
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: true), at: 0.6,
         [.schedule(gen: 1, after: 1.0, trigger: .commit)], "S3b 兜底失败后重试链继续")
    report(m.retriesLeft == 4, "S3b 重试预算 5→4")
}

// S4：第 5 次重试进行中收到 didFinish，空闲后兜底一次且每代只兜底一次
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0)
    var clock = 0.1
    for _ in 1...5 {
        _ = m.handle(.probeResult(gen: 1, outcome: .no, onHome: true), now: clock)
        clock += 1.0
        _ = m.handle(.timerFired(gen: 1, onHome: true), now: clock)
    }
    let t = clock
    report(m.retriesLeft == 0 && m.busy, "S4 第 5 次重试进行中")
    step(&m, .finished(onHome: true), at: t + 0.05, [], "S4 重试中 didFinish 只登记")
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: true), at: t + 0.1,
         [.schedule(gen: 1, after: 0.4, trigger: .finish)], "S4 空闲后按 0.5s 节流兜底一次")
    step(&m, .timerFired(gen: 1, onHome: true), at: t + 0.5,
         [.startProbe(gen: 1, trigger: .finish)], "S4 兜底探测发出")
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: true), at: t + 0.6, [], "S4 兜底后预算为 0 → 停止")
    step(&m, .finished(onHome: true), at: t + 0.7, [], "S4 每代只兜底一次")
}

// L1 / L2：取消类失败不扰动状态
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0.1)
    _ = m.handle(.probeResult(gen: 1, outcome: .no, onHome: true), now: 0.2)
    step(&m, .loadFailed(domain: "NSURLErrorDomain", code: -999), at: 0.25, [], "L1 -999 取消不算失败")
    step(&m, .timerFired(gen: 1, onHome: true), at: 1.2,
         [.startProbe(gen: 1, trigger: .commit)], "L1 状态未被扰动")
}
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0.1)
    _ = m.handle(.probeResult(gen: 1, outcome: .no, onHome: true), now: 0.2)
    step(&m, .loadFailed(domain: "WebKitErrorDomain", code: 102), at: 0.25, [], "L2 102 取消不算失败")
    step(&m, .timerFired(gen: 1, onHome: true), at: 1.2,
         [.startProbe(gen: 1, trigger: .commit)], "L2 状态未被扰动")
}

// L3：真实失败作废整代并复位重试 / 兜底状态
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0.1)
    _ = m.handle(.probeResult(gen: 1, outcome: .no, onHome: true), now: 0.2)
    step(&m, .loadFailed(domain: "NSURLErrorDomain", code: -1009), at: 0.3,
         [.cancelTimer, .showLoadError], "L3 真实失败 → 取消计时器并报错")
    report(m.generation == 2, "L3 代际递增")
    step(&m, .timerFired(gen: 1, onHome: true), at: 1.2, [], "L3 旧代计时器丢弃")
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: true), at: 1.3, [], "L3 旧代探测结果丢弃")
    step(&m, .cookieResult(gen: 1, onHome: true), at: 1.4, [], "L3 旧代 cookie 结果丢弃")
    report(m.retriesLeft == 5 && !m.busy && !m.finishPending, "L3 失败后复位重试与兜底状态")
}

// L4：交叉组合不能被误判为可忽略
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0.1)
    step(&m, .loadFailed(domain: "WebKitErrorDomain", code: -999), at: 0.2,
         [.showLoadError], "L4 交叉组合（WebKit, -999）→ 报错")
}
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0.1)
    step(&m, .loadFailed(domain: "NSURLErrorDomain", code: 102), at: 0.2,
         [.showLoadError], "L4 交叉组合（NSURL, 102）→ 报错")
}

// 节流
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    step(&m, .committed(onHome: true), at: 0, [.startProbe(gen: 1, trigger: .commit)], "空闲时 commit → 立即探测")
}
do {
    let pair = exhaustedMachine()
    var m = pair.0
    let last = pair.1
    report(!m.busy && m.timerTrigger == nil && m.retriesLeft == 0, "节流用例：预算耗尽后空闲")
    step(&m, .committed(onHome: true), at: last + 0.25,
         [.schedule(gen: 1, after: 0.25, trigger: .commit)], "距上次 0.25s → 延后 0.25s")
}
do {
    let pair = exhaustedMachine()
    var m = pair.0
    let last = pair.1
    step(&m, .committed(onHome: true), at: last + 0.5,
         [.startProbe(gen: 1, trigger: .commit)], "距上次恰好 0.5s → 立即探测")
}

// 离开主页
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    step(&m, .committed(onHome: false), at: 0.1, [], "离开主页：commit 不探测")
    step(&m, .finished(onHome: false), at: 0.2, [], "离开主页：finish 不探测")
    step(&m, .probeResult(gen: 1, outcome: .no, onHome: false), at: 0.3, [], "离开主页：no 不重试")
    report(m.retriesLeft == 5, "离开主页：不消耗重试预算")
}
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0)
    _ = m.handle(.probeResult(gen: 1, outcome: .no, onHome: true), now: 0.1)
    step(&m, .timerFired(gen: 1, onHome: false), at: 1.1, [], "离开主页：计时器到点丢弃")
    report(m.timerTrigger == nil, "离开主页：计时器被清除")
}

// 离站-1：URL 已离站但 didStart 尚未送达，yes 也不取 Cookie
do {
    var m = LoginProbeMachine()
    step(&m, .navigationStarted, at: 0, [], "离站-1 新导航 gen=1")
    step(&m, .committed(onHome: true), at: 0, [.startProbe(gen: 1, trigger: .commit)], "离站-1 commit 首探")
    step(&m, .probeResult(gen: 1, outcome: .yes, onHome: false), at: 0.125, [],
         "离站-1 离站 yes 不取 Cookie")
    report(!m.busy && !m.done, "离站-1 离站只清 busy，不置 done")
    report(m.generation == 1, "离站-1 离站不递增代次")
    report(m.timerTrigger == nil, "离站-1 离站不产生计时器")
    report(m.retriesLeft == 5, "离站-1 离站不消耗重试预算")
    report(!m.finishConsumed, "离站-1 离站不消费兜底")
    step(&m, .navigationStarted, at: 0.25, [], "离站-1 随后 didStart 新代无 cancelTimer")
    report(m.generation == 2, "离站-1 新导航 gen=2")
    step(&m, .committed(onHome: true), at: 0.75, [.startProbe(gen: 2, trigger: .commit)],
         "离站-1 新代照常探测")
}

// 离站-2：离站时的 cookieResult 不 accept
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0)
    step(&m, .probeResult(gen: 1, outcome: .yes, onHome: true), at: 0.125,
         [.extractCookie(gen: 1)], "离站-2 主页 yes 进入取 Cookie")
    report(m.busy, "离站-2 取 Cookie 期间 busy")
    step(&m, .cookieResult(gen: 1, onHome: false), at: 0.25, [], "离站-2 离站 cookie 不 accept")
    report(!m.done && !m.busy, "离站-2 离站不置 done 且清 busy")
    report(m.generation == 1 && m.timerTrigger == nil, "离站-2 离站不改代次与计时器")
    step(&m, .navigationStarted, at: 0.375, [], "离站-2 新导航 gen=2")
    step(&m, .cookieResult(gen: 1, onHome: true), at: 0.5, [], "离站-2 迟到的旧代 cookie 仍被丢弃")
    report(!m.done, "离站-2 旧代 cookie 不标记完成")
}

// 离站-3：离站丢弃不吞掉已登记的 finish
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.committed(onHome: true), now: 0)
    step(&m, .finished(onHome: true), at: 0.125, [], "离站-3 探测中 didFinish 只登记")
    report(m.finishPending, "离站-3 登记 finishPending")
    step(&m, .probeResult(gen: 1, outcome: .yes, onHome: false), at: 0.25, [],
         "离站-3 离站丢弃探测结果")
    report(m.finishPending && !m.finishConsumed, "离站-3 离站不吞掉已登记的 finish")
}

// 结束后
do {
    var m = LoginProbeMachine()
    _ = m.handle(.navigationStarted, now: 0)
    _ = m.handle(.probeResult(gen: 1, outcome: .yes, onHome: true), now: 0.1)
    step(&m, .cookieResult(gen: 1, onHome: true), at: 0.2, [.acceptCookie], "当前代 cookie 结果被接受")
    report(m.done, "接受后 done")
    step(&m, .navigationStarted, at: 0.3, [], "done 后任何事件都为空（导航）")
    step(&m, .committed(onHome: true), at: 0.4, [], "done 后任何事件都为空（commit）")
    step(&m, .timerFired(gen: 1, onHome: true), at: 0.5, [], "done 后任何事件都为空（计时器）")
}

// 常量
report(LoginProbePolicy.minimumInterval == 0.5, "最小间隔 0.5s")
report(LoginProbePolicy.retryDelay == 1.0, "重试延迟 1.0s")
report(LoginProbePolicy.maxRetries == 5, "最多重试 5 次")

print("\n\(passed) passed, \(failed) failed")
exit(failed == 0 ? 0 : 1)
