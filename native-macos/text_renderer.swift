// text_renderer.swift
// Native macOS CoreText / CoreGraphics high-DPI subtitle measurement & transparent PNG renderer.
// Matches Final Cut Pro Basic Title visual fidelity (pure white bold + soft Gaussian shadow, zero harsh outline).
//
// Usage:
//   text-renderer measure <input.json>   -> prints JSON with pixel widths per text item
//   text-renderer render  <input.json>   -> renders transparent PNG files for each subtitle item

import AppKit
import CoreGraphics
import CoreText
import Foundation

struct MeasureItem: Codable {
    let id: String
    let text: String
    let font_family: String
    let font_weight: String?
    let font_size: Double
    let brand_font_family: String?
    let brand_font_weight: String?
}

struct MeasureRequest: Codable {
    let items: [MeasureItem]
}

struct MeasureResultItem: Codable {
    let id: String
    let width: Double
    let height: Double
}

struct LineStyleItem: Codable {
    let text: String
    let font_size: Double
    let font_weight: String?
}

struct RenderItem: Codable {
    let id: String
    let text: String
    let output_path: String
    let canvas_width: Int
    let canvas_height: Int
    let font_family: String
    let font_weight: String?
    let font_size: Double
    let brand_font_family: String?
    let brand_font_weight: String?
    let line_styles: [LineStyleItem]?
    let x: Double
    let y: Double
    let align: String         // "left" | "center" | "right"
    let anchor: String        // "bottom-left" | "bottom-right" | "middle-left" | "middle-right" | "top-left" | "top-right" | "top-center" | "bottom-center" | "center"
    let safe_margin_x: Double?
    let safe_margin_y: Double?
    let line_spacing: Double?
    let shadow_blur: Double?
    let shadow_offset_x: Double?
    let shadow_offset_y: Double?
    let shadow_opacity: Double?
}

struct RenderRequest: Codable {
    let items: [RenderItem]
}

func resolveFont(family: String, weight: String?, size: CGFloat) -> NSFont {
    let w = (weight ?? "heavy").lowercased()
    var targetWeight: NSFont.Weight = .heavy
    var isLightOrReg = false
    var isMed = false
    if w.contains("black") { targetWeight = .black }
    else if w.contains("heavy") || w.contains("extrabold") { targetWeight = .heavy }
    else if w.contains("semibold") || w.contains("demibold") { targetWeight = .semibold; isMed = true }
    else if w.contains("bold") { targetWeight = .bold }
    else if w.contains("medium") { targetWeight = .medium; isMed = true }
    else if w.contains("light") || w.contains("thin") { targetWeight = .light; isLightOrReg = true }
    else if w.contains("regular") || w.contains("normal") || w.contains("book") { targetWeight = .regular; isLightOrReg = true }

    // Candidate PostScript / family names ordered by fidelity AND matching requested weight!
    var candidates: [String] = []
    let lf = family.lowercased()
    if lf.contains("source han") || lf.contains("noto sans cjk") || lf.contains("sc") || lf.contains("cn") {
        if isLightOrReg {
            candidates = [
                "SourceHanSansCN-Regular",
                "SourceHanSansCN-Normal",
                "SourceHanSansSC-Regular",
                "Source Han Sans CN Regular",
                "NotoSansCJKsc-Regular",
                "PingFangSC-Regular",
                "HiraginoSansGB-W3",
                "STHeitiSC-Light"
            ]
        } else if isMed {
            candidates = [
                "SourceHanSansCN-Medium",
                "SourceHanSansSC-Medium",
                "Source Han Sans CN Medium",
                "NotoSansCJKsc-Medium",
                "PingFangSC-Medium",
                "HiraginoSansGB-W6"
            ]
        } else {
            candidates = [
                "SourceHanSansCN-Heavy",
                "SourceHanSansSC-Heavy",
                "Source Han Sans CN Heavy",
                "SourceHanSansCN-Bold",
                "NotoSansCJKsc-Black",
                "NotoSansCJKsc-Bold",
                "PingFangSC-Semibold",
                "HiraginoSansGB-W6",
                "STHeitiSC-Medium"
            ]
        }
    } else if lf.contains("jp") || lf.contains("hiragino") {
        if isLightOrReg {
            candidates = [
                "NotoSansJP-Regular",
                "SourceHanSansJP-Regular",
                "HiraginoSans-W3",
                "HiraginoSans-W4",
                "HiraKakuProN-W3"
            ]
        } else if isMed {
            candidates = [
                "NotoSansJP-Medium",
                "NotoSansJP-SemiBold",
                "SourceHanSansJP-Medium",
                "HiraginoSans-W5",
                "HiraKakuProN-W6"
            ]
        } else {
            candidates = [
                "NotoSansJP-ExtraBold",
                "NotoSansJP-Black",
                "NotoSansJP-Bold",
                "SourceHanSansJP-Heavy",
                "HiraginoSans-W8",
                "HiraginoSans-W7",
                "HiraginoSans-W6",
                "HiraKakuProN-W6"
            ]
        }
    } else if lf.contains("montserrat") {
        if isLightOrReg {
            candidates = [
                "Montserrat-Regular",
                "Montserrat Regular",
                "Montserrat-Medium",
                "Montserrat"
            ]
        } else if isMed {
            candidates = [
                "Montserrat-Medium",
                "Montserrat-SemiBold",
                "Montserrat Medium",
                "Montserrat-Regular",
                "Montserrat"
            ]
        } else {
            candidates = [
                "Montserrat-ExtraBold",
                "Montserrat-Black",
                "Montserrat-Bold",
                "Montserrat ExtraBold",
                "Montserrat Bold",
                "Montserrat"
            ]
        }
    } else {
        candidates = [family]
    }

    let fm = NSFontManager.shared
    for name in candidates {
        if let f = NSFont(name: name, size: size) {
            return f
        }
        if isLightOrReg {
            if let f = fm.font(withFamily: name, traits: [], weight: 5, size: size) {
                return f
            }
        } else if isMed {
            if let f = fm.font(withFamily: name, traits: [], weight: 7, size: size) {
                return f
            }
        } else {
            if let f = fm.font(withFamily: name, traits: [.boldFontMask], weight: 10, size: size) {
                return f
            }
            if let f = fm.font(withFamily: name, traits: [.boldFontMask], weight: 9, size: size) {
                return f
            }
        }
    }
    return NSFont.systemFont(ofSize: size, weight: targetWeight)
}

func makeAttributes(font: NSFont, align: String, lineSpacing: CGFloat, shadowBlur: CGFloat, shadowOffX: CGFloat, shadowOffY: CGFloat, shadowOpacity: CGFloat) -> [NSAttributedString.Key: Any] {
    let para = NSMutableParagraphStyle()
    switch align.lowercased() {
    case "center": para.alignment = .center
    case "right": para.alignment = .right
    default: para.alignment = .left
    }
    para.lineSpacing = lineSpacing
    para.lineBreakMode = .byClipping

    let shadow = NSShadow()
    shadow.shadowColor = NSColor(white: 0.0, alpha: shadowOpacity)
    shadow.shadowBlurRadius = shadowBlur
    shadow.shadowOffset = NSSize(width: shadowOffX, height: shadowOffY)

    return [
        .font: font,
        .foregroundColor: NSColor.white,
        .paragraphStyle: para,
        .shadow: shadow
    ]
}

private let brandNameRegex = try! NSRegularExpression(
    pattern: "K\\s*[&＆]\\s*F\\s+CONCEPT",
    options: [.caseInsensitive]
)

func applyBrandFont(
    to attr: NSMutableAttributedString,
    brandFamily: String?,
    brandWeight: String?,
    lineWeight: String?,
    size: CGFloat
) {
    let text = attr.string
    let nsStr = text as NSString
    let fullRange = NSRange(location: 0, length: nsStr.length)
    guard fullRange.length > 0 else { return }
    let matches = brandNameRegex.matches(in: text, options: [], range: fullRange)
    guard !matches.isEmpty else { return }

    let targetFamily = (brandFamily?.isEmpty == false) ? brandFamily! : "Montserrat"
    let lw = (lineWeight ?? "").lowercased()
    let effWeight: String
    if lw.contains("regular") || lw.contains("normal") || lw.contains("light") || lw.contains("thin") {
        effWeight = "Regular"
    } else if lw.contains("medium") || lw.contains("semibold") {
        effWeight = "Medium"
    } else {
        effWeight = (brandWeight?.isEmpty == false) ? brandWeight! : "ExtraBold"
    }
    let brandFont = resolveFont(family: targetFamily, weight: effWeight, size: size)
    for m in matches {
        attr.addAttribute(.font, value: brandFont, range: m.range)
    }
}

func runMeasure(path: String) throws {
    let data = try Data(contentsOf: URL(fileURLWithPath: path))
    let req = try JSONDecoder().decode(MeasureRequest.self, from: data)
    var out: [MeasureResultItem] = []

    for item in req.items {
        let font = resolveFont(family: item.font_family, weight: item.font_weight, size: CGFloat(item.font_size))
        let attr = NSMutableAttributedString(string: item.text, attributes: [.font: font])
        applyBrandFont(
            to: attr,
            brandFamily: item.brand_font_family,
            brandWeight: item.brand_font_weight,
            lineWeight: item.font_weight,
            size: CGFloat(item.font_size)
        )
        let sz = attr.size()
        out.append(MeasureResultItem(id: item.id, width: Double(sz.width), height: Double(sz.height)))
    }

    let enc = JSONEncoder()
    let outData = try enc.encode(out)
    if let s = String(data: outData, encoding: .utf8) {
        print(s)
    }
}

func runRender(path: String) throws {
    let data = try Data(contentsOf: URL(fileURLWithPath: path))
    let req = try JSONDecoder().decode(RenderRequest.self, from: data)

    for item in req.items {
        let w = item.canvas_width
        let h = item.canvas_height

        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: w,
            pixelsHigh: h,
            bitsPerSample: 8,
            samplesPerPixel: 4,
            hasAlpha: true,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: 0,
            bitsPerPixel: 0
        ) else {
            throw NSError(domain: "TextRenderer", code: 1, userInfo: [NSLocalizedDescriptionKey: "Failed to allocate bitmap"])
        }
        rep.size = NSSize(width: w, height: h)

        NSGraphicsContext.saveGraphicsState()
        guard let ctx = NSGraphicsContext(bitmapImageRep: rep) else {
            throw NSError(domain: "TextRenderer", code: 2, userInfo: [NSLocalizedDescriptionKey: "Failed to create context"])
        }
        NSGraphicsContext.current = ctx
        ctx.shouldAntialias = true
        ctx.imageInterpolation = .high

        // Clear to fully transparent
        NSColor.clear.setFill()
        NSRect(x: 0, y: 0, width: w, height: h).fill()

        let scaleFactor = CGFloat(h) / 1080.0
        let lineSpacing = CGFloat(item.line_spacing ?? Double(item.font_size * 0.22))
        let shadowBlur = CGFloat(item.shadow_blur ?? Double(10.0 * scaleFactor))
        let shadowOffX = CGFloat(item.shadow_offset_x ?? Double(3.5 * scaleFactor))
        let shadowOffY = CGFloat(item.shadow_offset_y ?? Double(-3.5 * scaleFactor))
        let shadowOpacity = CGFloat(item.shadow_opacity ?? 0.78)

        let attrStr: NSAttributedString
        if let lstyles = item.line_styles, !lstyles.isEmpty {
            let mut = NSMutableAttributedString()
            for (idx, ls) in lstyles.enumerated() {
                let effLineWeight = ls.font_weight ?? item.font_weight
                let lFont = resolveFont(
                    family: item.font_family,
                    weight: effLineWeight,
                    size: CGFloat(ls.font_size)
                )
                let lAttrs = makeAttributes(
                    font: lFont,
                    align: item.align,
                    lineSpacing: lineSpacing,
                    shadowBlur: shadowBlur,
                    shadowOffX: shadowOffX,
                    shadowOffY: shadowOffY,
                    shadowOpacity: shadowOpacity
                )
                let suffix = (idx + 1 < lstyles.count) ? "\n" : ""
                let lineMut = NSMutableAttributedString(string: ls.text + suffix, attributes: lAttrs)
                applyBrandFont(
                    to: lineMut,
                    brandFamily: item.brand_font_family,
                    brandWeight: item.brand_font_weight,
                    lineWeight: effLineWeight,
                    size: CGFloat(ls.font_size)
                )
                mut.append(lineMut)
            }
            attrStr = mut
        } else {
            let font = resolveFont(family: item.font_family, weight: item.font_weight, size: CGFloat(item.font_size))
            let attrs = makeAttributes(
                font: font,
                align: item.align,
                lineSpacing: lineSpacing,
                shadowBlur: shadowBlur,
                shadowOffX: shadowOffX,
                shadowOffY: shadowOffY,
                shadowOpacity: shadowOpacity
            )
            let mut = NSMutableAttributedString(string: item.text, attributes: attrs)
            applyBrandFont(
                to: mut,
                brandFamily: item.brand_font_family,
                brandWeight: item.brand_font_weight,
                lineWeight: item.font_weight,
                size: CGFloat(item.font_size)
            )
            attrStr = mut
        }
        let textBounds = attrStr.boundingRect(
            with: NSSize(width: CGFloat(w), height: CGFloat(h)),
            options: [.usesLineFragmentOrigin, .usesFontLeading]
        )
        let tw = ceil(textBounds.width) + 8.0
        let th = ceil(textBounds.height) + 8.0

        // Input coordinates (item.x, item.y) are TOP-LEFT origin (y increases downward).
        // NSGraphicsContext / AppKit bitmap coordinates are BOTTOM-LEFT origin (y increases upward).
        let xTopLeft = CGFloat(item.x)
        let yTopLeft = CGFloat(item.y)

        var drawX: CGFloat = xTopLeft
        var drawYBottomLeft: CGFloat = CGFloat(h) - yTopLeft - th

        switch item.anchor.lowercased() {
        case "bottom-left":
            drawX = xTopLeft
            drawYBottomLeft = CGFloat(h) - yTopLeft
        case "bottom-right":
            drawX = xTopLeft - tw
            drawYBottomLeft = CGFloat(h) - yTopLeft
        case "middle-left":
            drawX = xTopLeft
            drawYBottomLeft = CGFloat(h) - yTopLeft - th / 2.0
        case "middle-right":
            drawX = xTopLeft - tw
            drawYBottomLeft = CGFloat(h) - yTopLeft - th / 2.0
        case "top-left":
            drawX = xTopLeft
            drawYBottomLeft = CGFloat(h) - yTopLeft - th
        case "top-right":
            drawX = xTopLeft - tw
            drawYBottomLeft = CGFloat(h) - yTopLeft - th
        case "top-center":
            drawX = xTopLeft - tw / 2.0
            drawYBottomLeft = CGFloat(h) - yTopLeft - th
        case "bottom-center":
            drawX = xTopLeft - tw / 2.0
            drawYBottomLeft = CGFloat(h) - yTopLeft
        case "center":
            drawX = xTopLeft - tw / 2.0
            drawYBottomLeft = CGFloat(h) - yTopLeft - th / 2.0
        default:
            drawX = xTopLeft
            drawYBottomLeft = CGFloat(h) - yTopLeft - th
        }

        // Strict safe-zone clamping so text NEVER flies out of the safe frame regardless of language length
        let minMarginX = CGFloat(item.safe_margin_x ?? Double(CGFloat(w) * 0.055))
        let minMarginY = CGFloat(item.safe_margin_y ?? Double(CGFloat(h) * 0.055))
        drawX = max(minMarginX, min(CGFloat(w) - tw - minMarginX, drawX))
        drawYBottomLeft = max(minMarginY, min(CGFloat(h) - th - minMarginY, drawYBottomLeft))

        let drawRect = NSRect(x: drawX, y: drawYBottomLeft, width: tw, height: th)
        // Render double soft shadow pass for crisp readability on bright skies/highlights (matching FCP)
        attrStr.draw(with: drawRect, options: [.usesLineFragmentOrigin, .usesFontLeading])

        NSGraphicsContext.restoreGraphicsState()

        guard let pngData = rep.representation(using: .png, properties: [:]) else {
            throw NSError(domain: "TextRenderer", code: 3, userInfo: [NSLocalizedDescriptionKey: "Failed to encode PNG"])
        }
        let outURL = URL(fileURLWithPath: item.output_path)
        try FileManager.default.createDirectory(at: outURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        try pngData.write(to: outURL)
    }

    print("{\"ok\":true,\"count\":\(req.items.count)}")
}

let args = CommandLine.arguments
if args.count < 3 {
    fputs("Usage: text-renderer <measure|render> <json_path>\n", stderr)
    exit(1)
}

do {
    switch args[1] {
    case "measure":
        try runMeasure(path: args[2])
    case "render":
        try runRender(path: args[2])
    default:
        fputs("Unknown command: \(args[1])\n", stderr)
        exit(1)
    }
} catch {
    fputs("Error: \(error.localizedDescription)\n", stderr)
    exit(1)
}
