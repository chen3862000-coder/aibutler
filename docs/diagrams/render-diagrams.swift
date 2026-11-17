import AppKit

let outputDirectory = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "diagrams"
let ink = NSColor(calibratedRed: 0.12, green: 0.18, blue: 0.27, alpha: 1)
let muted = NSColor(calibratedRed: 0.34, green: 0.41, blue: 0.50, alpha: 1)
let blue = NSColor(calibratedRed: 0.88, green: 0.93, blue: 0.99, alpha: 1)
let teal = NSColor(calibratedRed: 0.87, green: 0.96, blue: 0.94, alpha: 1)
let violet = NSColor(calibratedRed: 0.93, green: 0.90, blue: 0.98, alpha: 1)
let amber = NSColor(calibratedRed: 1.00, green: 0.95, blue: 0.85, alpha: 1)
let green = NSColor(calibratedRed: 0.88, green: 0.95, blue: 0.88, alpha: 1)
let pale = NSColor(calibratedRed: 0.96, green: 0.97, blue: 0.98, alpha: 1)
let border = NSColor(calibratedRed: 0.69, green: 0.75, blue: 0.82, alpha: 1)

func rect(_ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat) -> NSRect {
    NSRect(x: x, y: y, width: w, height: h)
}

func text(_ value: String, _ bounds: NSRect, size: CGFloat = 17, color: NSColor = ink, bold: Bool = false, align: NSTextAlignment = .center) {
    let paragraph = NSMutableParagraphStyle()
    paragraph.alignment = align
    paragraph.lineBreakMode = .byWordWrapping
    let font = bold ? NSFont.boldSystemFont(ofSize: size) : NSFont.systemFont(ofSize: size)
    let attrs: [NSAttributedString.Key: Any] = [
        .font: font,
        .foregroundColor: color,
        .paragraphStyle: paragraph,
    ]
    let measured = (value as NSString).boundingRect(
        with: NSSize(width: bounds.width, height: .greatestFiniteMagnitude),
        options: [.usesLineFragmentOrigin, .usesFontLeading],
        attributes: attrs
    )
    let target = NSRect(
        x: bounds.minX,
        y: bounds.midY - measured.height / 2,
        width: bounds.width,
        height: measured.height + 2
    )
    (value as NSString).draw(in: target, withAttributes: attrs)
}

func box(_ title: String, _ subtitle: String, _ frame: NSRect, fill: NSColor, titleSize: CGFloat = 18) {
    let shape = NSBezierPath(roundedRect: frame, xRadius: 12, yRadius: 12)
    fill.setFill()
    shape.fill()
    border.setStroke()
    shape.lineWidth = 1.5
    shape.stroke()
    text(title, rect(frame.minX + 12, frame.midY + 5, frame.width - 24, 28), size: titleSize, bold: true)
    text(subtitle, rect(frame.minX + 16, frame.minY + 10, frame.width - 32, frame.height * 0.42), size: 13, color: muted)
}

func lane(_ title: String, _ frame: NSRect) {
    let shape = NSBezierPath(roundedRect: frame, xRadius: 15, yRadius: 15)
    pale.setFill()
    shape.fill()
    border.setStroke()
    shape.lineWidth = 1.2
    shape.setLineDash([6, 4], count: 2, phase: 0)
    shape.stroke()
    text(title, rect(frame.minX + 20, frame.maxY - 38, frame.width - 40, 22), size: 14, color: muted, bold: true, align: .left)
}

func arrow(_ start: NSPoint, _ end: NSPoint, color: NSColor = ink, dashed: Bool = false) {
    let path = NSBezierPath()
    path.move(to: start)
    path.line(to: end)
    path.lineWidth = 2
    path.lineCapStyle = .round
    if dashed { path.setLineDash([7, 5], count: 2, phase: 0) }
    color.setStroke()
    path.stroke()
    let angle = atan2(end.y - start.y, end.x - start.x)
    let length: CGFloat = 9
    let a = NSPoint(x: end.x - length * cos(angle - .pi / 6), y: end.y - length * sin(angle - .pi / 6))
    let b = NSPoint(x: end.x - length * cos(angle + .pi / 6), y: end.y - length * sin(angle + .pi / 6))
    let head = NSBezierPath()
    head.move(to: end)
    head.line(to: a)
    head.move(to: end)
    head.line(to: b)
    head.lineWidth = 2
    color.setStroke()
    head.stroke()
}

func elbowArrow(_ points: [NSPoint], color: NSColor = muted) {
    guard let first = points.first, let last = points.last, let previous = points.dropLast().last else { return }
    let path = NSBezierPath()
    path.move(to: first)
    for point in points.dropFirst() { path.line(to: point) }
    path.lineWidth = 2
    path.setLineDash([7, 5], count: 2, phase: 0)
    color.setStroke()
    path.stroke()
    let angle = atan2(last.y - previous.y, last.x - previous.x)
    let length: CGFloat = 9
    let a = NSPoint(x: last.x - length * cos(angle - .pi / 6), y: last.y - length * sin(angle - .pi / 6))
    let b = NSPoint(x: last.x - length * cos(angle + .pi / 6), y: last.y - length * sin(angle + .pi / 6))
    let head = NSBezierPath()
    head.move(to: last)
    head.line(to: a)
    head.move(to: last)
    head.line(to: b)
    head.lineWidth = 2
    color.setStroke()
    head.stroke()
}

func exportPNG(_ name: String, _ size: NSSize, _ draw: () -> Void) throws {
    let image = NSImage(size: size)
    image.lockFocus()
    NSColor.white.setFill()
    rect(0, 0, size.width, size.height).fill()
    draw()
    image.unlockFocus()
    guard
        let tiff = image.tiffRepresentation,
        let bitmap = NSBitmapImageRep(data: tiff),
        let png = bitmap.representation(using: .png, properties: [:])
    else {
        throw NSError(domain: "AIButlerDiagram", code: 1)
    }
    try png.write(to: URL(fileURLWithPath: outputDirectory).appendingPathComponent(name))
}

func architecture() throws {
    try exportPNG("aibutler-architecture.png", NSSize(width: 1800, height: 1200)) {
        text("AIButler MaaS | System Architecture", rect(70, 1135, 1660, 38), size: 30, bold: true)
        text("KMaaS-managed MaaSGateway with tenant-scoped models, real local inference, and research metering", rect(70, 1104, 1660, 22), size: 16, color: muted)

        lane("INFERENCE DATA PLANE  |  synchronous requests", rect(55, 620, 1690, 445))
        box("Clients", "Applications • SDKs • people", rect(95, 930, 245, 82), fill: blue, titleSize: 19)
        box("Optional edge", "Cloudflare DNS • WAF • Access", rect(395, 930, 280, 82), fill: amber, titleSize: 17)
        box("MaaSGateway / Envoy", "ext_authz • routing • limits • telemetry", rect(735, 920, 440, 100), fill: teal, titleSize: 20)
        arrow(NSPoint(x: 340, y: 971), NSPoint(x: 395, y: 971))
        arrow(NSPoint(x: 675, y: 971), NSPoint(x: 735, y: 971))

        box("MaaSGateway / LiteLLM", "OpenAI-compatible API • token usage\nLLM • embedding • multimodal", rect(150, 805, 450, 85), fill: violet, titleSize: 18)
        box("gateway-auth", "ext_authz • OIDC/JWKS\nTenant policy • Redis quota", rect(660, 805, 270, 85), fill: violet, titleSize: 17)
        box("KServe custom predictors", "Non-LLM • typed model APIs\nExact /custom/<model> route", rect(990, 805, 660, 85), fill: green, titleSize: 18)
        arrow(NSPoint(x: 790, y: 920), NSPoint(x: 520, y: 890))
        arrow(NSPoint(x: 850, y: 920), NSPoint(x: 795, y: 890))
        arrow(NSPoint(x: 1120, y: 920), NSPoint(x: 1320, y: 890))

        box("External providers", "DeepSeek etc. • tenant-authorized\nNo unauthorized failover", rect(150, 705, 300, 75), fill: amber, titleSize: 16)
        box("KServe InferenceServices", "Qwen host proxy • MiniLM ONNX\nmock/fixture services", rect(600, 705, 420, 75), fill: green, titleSize: 16)
        arrow(NSPoint(x: 300, y: 805), NSPoint(x: 300, y: 780), color: muted)
        arrow(NSPoint(x: 520, y: 805), NSPoint(x: 760, y: 780), color: muted)

        box("Mac host runtime", "vLLM-Metal • Qwen behind KServe proxy", rect(600, 625, 420, 70), fill: blue, titleSize: 15)
        box("Cluster / cloud runtimes", "MiniLM • vision • custom serving", rect(1080, 625, 570, 70), fill: blue, titleSize: 15)
        arrow(NSPoint(x: 810, y: 705), NSPoint(x: 810, y: 695), color: muted)
        arrow(NSPoint(x: 980, y: 705), NSPoint(x: 1140, y: 695), color: muted)
        arrow(NSPoint(x: 1320, y: 805), NSPoint(x: 1320, y: 695), color: muted)

        lane("CONTROL PLANE  |  asynchronous reconciliation; never in the request hot path", rect(55, 345, 1690, 240))
        box("Admins", "Platform / tenant APIs", rect(95, 415, 240, 82), fill: blue, titleSize: 18)
        box("KMaaS API", "Authentication • RBAC\nUsage • pricing • desired state", rect(395, 415, 280, 82), fill: violet, titleSize: 18)
        box("CRDs", "Tenant • ModelService • MaaSGateway\nModelAccessPolicy • TenantQuota", rect(735, 415, 340, 82), fill: teal, titleSize: 16)
        box("Python Operator", "Resolve ready KServe refs\nCompile • validate • rollout", rect(1135, 415, 320, 82), fill: violet, titleSize: 17)
        box("Kubernetes / KServe", "Namespaces • quotas\nRBAC • NetworkPolicy", rect(1510, 415, 195, 82), fill: green, titleSize: 15)
        arrow(NSPoint(x: 335, y: 456), NSPoint(x: 395, y: 456), color: muted)
        arrow(NSPoint(x: 675, y: 456), NSPoint(x: 735, y: 456), color: muted)
        arrow(NSPoint(x: 1075, y: 456), NSPoint(x: 1135, y: 456), color: muted)
        arrow(NSPoint(x: 1455, y: 456), NSPoint(x: 1510, y: 456), color: muted)
        text("Operator writes revisioned Envoy/LiteLLM ConfigMaps; MaaSGateway reports Ready after rollout", rect(960, 535, 740, 22), size: 13, color: muted)

        lane("SHARED PLATFORM SERVICES", rect(55, 75, 1690, 205))
        box("Identity", "OIDC/JWKS • dev issuer local", rect(95, 135, 250, 78), fill: blue, titleSize: 17)
        box("PostgreSQL", "Metadata • usage ledger\npricing • adjustments", rect(385, 135, 270, 78), fill: teal, titleSize: 17)
        box("Redis", "Distributed RPM/TPM\nquota • spend state", rect(695, 135, 285, 78), fill: amber, titleSize: 17)
        box("Observability", "Prometheus • Grafana\nJSON logs • alerts", rect(1020, 135, 280, 78), fill: green, titleSize: 17)
        box("Model storage", "Host model volumes • images\nPVC / object store", rect(1340, 135, 330, 78), fill: violet, titleSize: 17)
    }
}

func dataFlow() throws {
    try exportPNG("aibutler-data-flow.png", NSSize(width: 1800, height: 1200)) {
        text("AIButler MaaS | Data Flow", rect(70, 1135, 1660, 38), size: 30, bold: true)
        text("Tenant-scoped inference, asynchronous config publication, and request-count metering", rect(70, 1104, 1660, 22), size: 16, color: muted)

        lane("1  |  INFERENCE REQUEST / RESPONSE", rect(55, 750, 1690, 300))
        box("Client", "Credential + model request", rect(95, 865, 240, 82), fill: blue, titleSize: 18)
        box("Envoy", "Authenticate • derive tenant\nAuthorize model • route", rect(405, 865, 310, 82), fill: teal, titleSize: 18)
        box("Protocol branch", "LLM-compatible\nor custom API", rect(785, 865, 290, 82), fill: amber, titleSize: 17)
        arrow(NSPoint(x: 335, y: 906), NSPoint(x: 405, y: 906))
        arrow(NSPoint(x: 715, y: 906), NSPoint(x: 785, y: 906))
        box("LiteLLM", "Logical model -> KServe\nLLM / embedding / multimodal", rect(185, 780, 470, 72), fill: violet, titleSize: 17)
        box("KServe predictor", "Self-hosted runtime", rect(760, 780, 340, 72), fill: green, titleSize: 17)
        box("KServe custom service", "MobileNet / typed API", rect(1190, 780, 390, 72), fill: green, titleSize: 17)
        arrow(NSPoint(x: 900, y: 865), NSPoint(x: 500, y: 852))
        arrow(NSPoint(x: 965, y: 865), NSPoint(x: 930, y: 852))
        arrow(NSPoint(x: 1040, y: 865), NSPoint(x: 1385, y: 852))

        lane("2  |  USAGE / TELEMETRY", rect(55, 500, 1690, 205))
        box("Envoy events", "Route • status • latency", rect(100, 555, 330, 82), fill: teal, titleSize: 17)
        box("LiteLLM usage", "Provider-reported / estimated tokens", rect(500, 555, 370, 82), fill: violet, titleSize: 16)
        box("Normalize", "Tenant • request ID • units • source", rect(940, 555, 360, 82), fill: amber, titleSize: 16)
        box("PostgreSQL", "Research usage / cost records", rect(1370, 555, 300, 82), fill: green, titleSize: 16)
        arrow(NSPoint(x: 430, y: 596), NSPoint(x: 500, y: 596), color: muted)
        arrow(NSPoint(x: 870, y: 596), NSPoint(x: 940, y: 596), color: muted)
        arrow(NSPoint(x: 1300, y: 596), NSPoint(x: 1370, y: 596), color: muted)

        lane("3  |  KMaaS MANAGEMENT / GATEWAY PUBLICATION", rect(55, 90, 1690, 350))
        box("Admin / tenant", "Management API", rect(95, 225, 235, 82), fill: blue, titleSize: 17)
        box("KMaaS API", "Auth • RBAC • audit", rect(385, 225, 270, 82), fill: violet, titleSize: 17)
        box("Desired state CRDs", "MaaSGateway • Tenant\nModelService • modelGrants", rect(710, 225, 340, 82), fill: teal, titleSize: 16)
        box("Python Operator", "Resolve ready KServe refs\nCompile • validate • reconcile", rect(1105, 225, 345, 82), fill: violet, titleSize: 16)
        box("Gateway config", "Revisioned ConfigMaps\nMounted by Envoy + LiteLLM", rect(1505, 225, 190, 82), fill: green, titleSize: 14)
        arrow(NSPoint(x: 330, y: 266), NSPoint(x: 385, y: 266), color: muted)
        arrow(NSPoint(x: 655, y: 266), NSPoint(x: 710, y: 266), color: muted)
        arrow(NSPoint(x: 1050, y: 266), NSPoint(x: 1105, y: 266), color: muted)
        arrow(NSPoint(x: 1450, y: 266), NSPoint(x: 1505, y: 266), color: muted)
        text("Validate → publish revision → activate when both Gateway Deployments are ready", rect(1070, 155, 610, 22), size: 13, color: muted)
        text("No synchronous KMaaS lookup per inference request", rect(160, 115, 1450, 22), size: 13, color: muted)
    }
}


func lifeline(_ name: String, _ subtitle: String, x: CGFloat, fill: NSColor, top: CGFloat, bottom: CGFloat, width: CGFloat = 210) {
    let path = NSBezierPath()
    path.move(to: NSPoint(x: x, y: top))
    path.line(to: NSPoint(x: x, y: bottom))
    path.lineWidth = 1
    path.setLineDash([4, 5], count: 2, phase: 0)
    border.setStroke()
    path.stroke()
    box(name, subtitle, rect(x - width / 2, top + 6, width, 72), fill: fill, titleSize: 15)
}

func seqMessage(_ number: Int, _ from: CGFloat, _ to: CGFloat, y: CGFloat, label: String, dashed: Bool = false, color: NSColor = ink) {
    arrow(NSPoint(x: from, y: y), NSPoint(x: to, y: y), color: color, dashed: dashed)
    let mid = (from + to) / 2
    let width: CGFloat = min(max(abs(to - from) + 70, 200), 430)
    let left = min(max(mid - width / 2, 60), 1800 - width - 60)
    text("\(number). \(label)", rect(left, y + 6, width, 20), size: 12, color: muted)
}

func seqSelf(_ number: Int, _ x: CGFloat, _ y: CGFloat, label: String) {
    arrow(NSPoint(x: x, y: y), NSPoint(x: x + 70, y: y), color: ink)
    text("\(number). \(label)", rect(x + 84, y - 9, 300, 18), size: 12, color: muted)
}

func seqNote(_ x: CGFloat, _ y: CGFloat, _ label: String, width: CGFloat = 300) {
    let frame = rect(x - width / 2, y - 26, width, 40)
    let shape = NSBezierPath(roundedRect: frame, xRadius: 6, yRadius: 6)
    amber.withAlphaComponent(0.7).setFill()
    shape.fill()
    border.setStroke()
    shape.lineWidth = 1
    shape.stroke()
    text(label, rect(frame.minX + 8, frame.midY - 9, frame.width - 16, 18), size: 11, color: ink)
}

func operatorSequence() throws {
    try exportPNG("aibutler-operator-sequence.png", NSSize(width: 1800, height: 1080)) {
        text("AIButler | KMaaS Operator Reconciliation Sequence", rect(70, 1022, 1660, 34), size: 27, bold: true)
        text("Tenant intent, model services, and gateway revisions reconcile asynchronously.", rect(70, 996, 1660, 20), size: 14, color: muted)

        let top: CGFloat = 920
        let bottom: CGFloat = 200
        lifeline("Admin / tenant owner", "OIDC JWT or admin token", x: 190, fill: blue, top: top, bottom: bottom)
        lifeline("KMaaS API", "roles + tenant scope", x: 440, fill: violet, top: top, bottom: bottom)
        lifeline("Platform CRs", "Tenant • ModelService\nMaaSGateway", x: 700, fill: teal, top: top, bottom: bottom)
        lifeline("Python Operator", "Kopf watch + timer", x: 960, fill: violet, top: top, bottom: bottom)
        lifeline("Kubernetes / KServe", "namespaces • RBAC\nInferenceServices", x: 1230, fill: green, top: top, bottom: bottom)
        lifeline("Envoy + LiteLLM", "system namespace", x: 1520, fill: teal, top: top, bottom: bottom)

        seqMessage(1, 190, 440, y: 696, label: "create/update tenant or model service")
        seqMessage(2, 440, 700, y: 758, label: "persist desired state (CR)")
        seqMessage(3, 700, 960, y: 820, label: "watch event", dashed: true, color: muted)
        seqNote(960, 645, "Validate references, build desired objects", width: 340)
        seqMessage(4, 960, 1230, y: 596, label: "ensure namespace, quota, NetworkPolicy, RBAC")
        seqMessage(5, 960, 1230, y: 534, label: "create/replace InferenceService")
        seqMessage(6, 960, 700, y: 472, label: "patch status: ready / conditions", dashed: true, color: muted)
        seqNote(960, 420, "Gateway publish: compile tenants + catalog", width: 350)
        seqMessage(7, 960, 700, y: 358, label: "read grants + published catalog", dashed: true, color: muted)
        seqMessage(8, 960, 1230, y: 296, label: "write revisioned ConfigMaps")
        seqMessage(9, 960, 1520, y: 234, label: "patch Deployment revision + await rollout")
        seqMessage(10, 1520, 960, y: 172, label: "available replicas = desired", dashed: true, color: muted)
        seqMessage(11, 960, 700, y: 110, label: "MaaSGateway Ready / lastGoodRevision")

        text("Rollback: if either Deployment cannot serve the new revision, prior ConfigMaps and pod templates are restored.", rect(120, 60, 1560, 20), size: 12, color: muted)
    }
}

func inferenceSequence() throws {
    try exportPNG("aibutler-inference-sequence.png", NSSize(width: 1800, height: 1080)) {
        text("AIButler | Inference Authorization, Quota, and Metering", rect(70, 1022, 1660, 34), size: 26, bold: true)
        text("Authorize before injecting an upstream key; attribute usage asynchronously.", rect(70, 996, 1660, 20), size: 14, color: muted)

        let top: CGFloat = 920
        let bottom: CGFloat = 165
        lifeline("Client", "OpenAI-compatible", x: 145, fill: blue, top: top, bottom: bottom, width: 180)
        lifeline("Envoy", "ingress + ext_authz", x: 365, fill: teal, top: top, bottom: bottom, width: 180)
        lifeline("gateway-auth", "identity • policy • quota", x: 590, fill: violet, top: top, bottom: bottom, width: 190)
        lifeline("Redis", "shared counters", x: 815, fill: amber, top: top, bottom: bottom, width: 170)
        lifeline("LiteLLM", "logical models", x: 1035, fill: violet, top: top, bottom: bottom, width: 180)
        lifeline("KServe / host", "Qwen • MiniLM • DeepSeek", x: 1260, fill: green, top: top, bottom: bottom, width: 190)
        lifeline("KMaaS API", "usage ingest", x: 1470, fill: teal, top: top, bottom: bottom, width: 170)
        lifeline("PostgreSQL", "ledger + pricing", x: 1680, fill: green, top: top, bottom: bottom, width: 170)

        seqMessage(1, 145, 365, y: 810, label: "request + Bearer credential")
        seqNote(365, 760, "Lua: move credential to x-aibutler-client-auth", width: 330)
        seqMessage(2, 365, 590, y: 700, label: "ext_authz: method, path, body")
        seqNote(590, 645, "Verify OIDC JWT (cached JWKS) or static token", width: 330)
        seqSelf(3, 590, 595, label: "check tenant grant + published model")
        seqMessage(4, 590, 815, y: 540, label: "atomic reserve RPM / TPM / budget")
        seqMessage(5, 815, 590, y: 490, label: "allowed or limit exceeded", dashed: true, color: muted)
        seqNote(590, 440, "Deny → 401/403/405/429, no upstream key", width: 320)
        seqMessage(6, 590, 365, y: 388, label: "200 + tenant, model, internal key", dashed: true, color: muted)
        seqMessage(7, 365, 1035, y: 340, label: "forward with injected upstream key")
        seqMessage(8, 1035, 1260, y: 292, label: "OpenAI call to KServe / provider")
        seqMessage(9, 1260, 1035, y: 244, label: "response + token usage", dashed: true, color: muted)
        seqMessage(10, 1035, 365, y: 196, label: "streamed or buffered response", dashed: true, color: muted)
        seqMessage(11, 1035, 1470, y: 148, label: "async usage callback", dashed: true, color: muted)
        seqMessage(12, 1470, 1680, y: 100, label: "price + ledger insert")

        text("Quota denial never consumes units; metering failures never block inference.", rect(120, 52, 1000, 18), size: 12, color: muted)
        text("Tenant identity comes only from the credential or JWT claim.", rect(120, 30, 1000, 18), size: 12, color: muted)
    }
}
do {
    try architecture()
    try dataFlow()
    try operatorSequence()
    try inferenceSequence()
} catch {
    fputs("Diagram rendering failed: \(error)\n", stderr)
    exit(1)
}
