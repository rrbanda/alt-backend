import AppKit

// Bundle the reviewed host modules in Resources/scripts. No caller-provided path.
final class RankedPanel: NSObject, NSApplicationDelegate {
    let window = NSWindow(contentRect: NSMakeRect(0,0,720,520),
                          styleMask: [.titled,.closable,.resizable], backing: .buffered, defer: false)
    let policy = NSTextView(), status = NSTextField(wrappingLabelWithString: "")
    let enable = NSButton(title: "Enable Auto Paper", target: nil, action: nil)
    let pause = NSButton(title: "Pause Auto Paper", target: nil, action: nil)
    let stop = NSButton(title: "Stop Auto Paper", target: nil, action: nil)
    let floor = NSTextField(string:"")
    let quoteReview = NSButton(title:"Review SPY target exception",target:nil,action:nil)
    var exceptional = false
    var reviewed: Data?, ref = "", busy = false
    func applicationDidFinishLaunching(_ n: Notification) {
        window.title = "Altoguarda Paper · ALT-MOM-01"
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true; scroll.documentView = policy
        policy.isEditable = false; policy.isVerticallyResizable = true
        policy.textContainer?.widthTracksTextView = true
        let controls = NSStackView(views: [enable,pause,stop])
        floor.placeholderString="Owner minimum sell limit (USD)"
        floor.widthAnchor.constraint(equalToConstant:245).isActive=true
        quoteReview.target=self; quoteReview.action = #selector(clicked(_:))
        let stack = NSStackView(views: [status,NSStackView(views:[floor,quoteReview]),scroll,controls])
        stack.orientation = .vertical; stack.alignment = .leading; stack.spacing = 12
        let content = window.contentView!
        content.addSubview(stack); stack.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([stack.leadingAnchor.constraint(equalTo: content.leadingAnchor,constant:16),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor,constant:-16),
            stack.topAnchor.constraint(equalTo: content.topAnchor,constant:16),
            stack.bottomAnchor.constraint(equalTo: content.bottomAnchor,constant:-16),
            scroll.widthAnchor.constraint(equalTo: stack.widthAnchor)])
        for b in [enable,pause,stop] { b.target = self; b.action = #selector(clicked(_:)) }
        window.center(); window.makeKeyAndOrderFront(nil); NSApp.activate(ignoringOtherApps:true)
        invoke("review-auto-paper")
    }
    @objc func clicked(_ b: NSButton) {
        guard !busy, window.isKeyWindow, NSApp.isActive, let e = NSApp.currentEvent,
              [.leftMouseUp,.leftMouseDown,.keyDown,.keyUp].contains(e.type) else { return }
        if b === enable && reviewed != nil { invoke("enable-auto-paper") }
        if b === pause { invoke("pause-auto-paper") }
        if b === stop { invoke("stop-auto-paper") }
        if b === quoteReview && !floor.stringValue.isEmpty {
            invoke("review-auto-paper", floorValue:floor.stringValue)
        }
    }
    func invoke(_ action: String, floorValue:String? = nil) {
        guard !busy else { return }
        busy = true
        for b in [enable,pause,stop,quoteReview] { b.isEnabled = false }
        floor.isEditable = false
        let body = reviewed, displayed = ref
        reviewed = nil; ref = ""
        DispatchQueue.global().async {
            var packet: Data?, hash = "", message = ""
            do {
                let p = Process(), out = Pipe(), input = Pipe()
                let resources = Bundle.main.resourceURL!
                p.executableURL = URL(fileURLWithPath:"/usr/bin/python3")
                p.environment = ["HOME":NSHomeDirectory(),"PATH":"/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin","LANG":"en_US.UTF-8"]
                p.arguments = ["-I","-S","-B","-c",
                    "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('scripts.alt_mom_admin',run_name='__main__')",
                    resources.path,action] + (action == "enable-auto-paper" ? ["--review-ref",displayed] : []) + (floorValue.map { ["--floor",$0] } ?? [])
                p.standardOutput = out; p.standardError = FileHandle.nullDevice; p.standardInput = input
                try p.run()
                if action == "enable-auto-paper", let bytes = body { try input.fileHandleForWriting.write(contentsOf: bytes) }
                input.fileHandleForWriting.closeFile()
                let data = out.fileHandleForReading.readDataToEndOfFile(); p.waitUntilExit()
                guard p.terminationStatus == 0, let row = try JSONSerialization.jsonObject(with:data) as? [String:Any] else {
                    throw NSError(domain:"Local service",code:1)
                }
                if action == "review-auto-paper", let b = row["policy"] as? [String:Any], let r = row["ref"] as? String {
                    packet = try JSONSerialization.data(withJSONObject:b,options:[.sortedKeys,.prettyPrinted])
                    hash = r
                    message = floorValue.map { "One SPY target replacement at a fresh bid ≥ $\($0). Stop remains linked and can fill lower. Limit can remain unfilled. Review exact terms below." } ?? "Review the recurring Paper policy below. Account …7e7f."
                } else if action == "enable-auto-paper" && ((row["pendingConsent"] as? String) == displayed || (row["review"] as? String) == displayed) {
                    message = "Consent recorded. Qualification is required before entries."
                } else if action == "pause-auto-paper" || action == "stop-auto-paper" {
                    message = "Control transaction committed."
                } else { message = "Unexpected receipt. Check automation status." }
            } catch { message = "Control result unconfirmed. Check local service status before retrying." }
            let result = (packet,hash,message)
            DispatchQueue.main.async {
                self.busy = false; self.reviewed = result.0; self.ref = result.1
                self.enable.isEnabled = result.0 != nil; self.pause.isEnabled = true; self.stop.isEnabled = true
                self.quoteReview.isEnabled=true; self.floor.isEditable = floorValue==nil
                self.enable.title = floorValue==nil ? "Enable Auto Paper" : "Approve SPY target reprice & enable"
                self.status.stringValue = result.2
                if let b = result.0 { self.policy.string = String(decoding:b,as:UTF8.self) }
            }
        }
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}
let app = NSApplication.shared, panel = RankedPanel()
app.setActivationPolicy(.regular); app.delegate = panel; app.run()
