// helper/login_helper/CookieSelection.swift — PHPSESSID 选取纯逻辑（协议 v1）
// 从 main.swift 的 extractCookie 抽出，行为逐字不变；只依赖 Foundation，不碰 WKWebView，
// 便于 swiftc 单测（packaging/test_login_helper.sh）。本文件不做任何输出；
// 「stderr 绝不出现 Cookie 值」的红线约束见 main.swift。
import Foundation

func isValidCookieValue(_ v: String) -> Bool {
    guard !v.isEmpty, v.utf8.count <= 4096 else { return false }
    return v.unicodeScalars.allSatisfy { s in
        s.value >= 0x21 && s.value <= 0x7E && !";,\"\\".unicodeScalars.contains(s)
    }
}

func bareDomain(_ c: HTTPCookie) -> String {
    c.domain.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "."))
}

/// 选取结果。与协议 v1 的映射由 main.swift 的 extractCookie 完成：
/// ok → status=ok；noCookie → no_cookie；ambiguousCookie → ambiguous_cookie；invalidCookie → invalid_cookie。
enum CookieSelection {
    case ok(String)   // 完整 Cookie 头值：PHPSESSID=<value>
    case noCookie
    case ambiguousCookie
    case invalidCookie
}

/// 规则：name==PHPSESSID → 未过期 → 域白名单 pixiv.net/www.pixiv.net → 按值去重
/// → 多值时收窄到 bareDomain==pixiv.net → 恰好一个 → isValidCookieValue。
func selectLoginCookie(_ cookies: [HTTPCookie], now: Date) -> CookieSelection {
    let matches = cookies.filter { c in
        guard c.name == "PHPSESSID" else { return false }
        if let exp = c.expiresDate, exp <= now { return false }
        let d = bareDomain(c)
        return d == "pixiv.net" || d == "www.pixiv.net"
    }
    var values = Set(matches.map { $0.value })
    if values.count > 1 { values = Set(matches.filter { bareDomain($0) == "pixiv.net" }.map { $0.value }) }
    guard values.count == 1, let v = values.first else {
        return values.isEmpty ? .noCookie : .ambiguousCookie
    }
    guard isValidCookieValue(v) else { return .invalidCookie }
    return .ok("PHPSESSID=" + v)
}
