import AppKit

// Bundle the reviewed host modules in Resources/scripts. No caller-provided path.
final class RankedPanel: NSObject, NSApplicationDelegate {
    let window = NSWindow(contentRect: NSMakeRect(0,0,720,520),
                          styleMask: [.titled,.closable,.resizable], backing: .buffered, defer: false)
    let policy = NSTextView(), status = NSTextField(wrappingLabelWithString: "")
    let enable = NSButton(title: "Enable Auto Paper", target: nil, action: nil)
    let pause = NSButton(title: "Pause Auto Paper", target: nil, action: nil)
    let stop = NSButton(title: "Stop Auto Paper", target: nil, action: nil)
    let ceiling = NSTextField(string:"")
    let validationReview = NSButton(title:"Review one GILD Paper test",target:nil,action:nil)
    var validationPacket = false
    var reviewed: Data?, ref = "", busy = false
    func applicationDidFinishLaunching(_ n: Notification) {
        window.title = "Altoguarda Paper · ALT-MOM-01"
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true; scroll.documentView = policy
        policy.isEditable = false; policy.isVerticallyResizable = true
        policy.textContainer?.widthTracksTextView = true
        let controls = NSStackView(views: [enable,pause,stop])
        ceiling.placeholderString="Owner maximum buy price (USD)"
        ceiling.widthAnchor.constraint(equalToConstant:230).isActive=true
        validationReview.target=self; validationReview.action = #selector(clicked(_:))
        let stack = NSStackView(views: [status,scroll,NSStackView(views:[ceiling,validationReview]),controls])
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
        if b === validationReview { invoke("review-validation-once") }
        if b === enable && reviewed != nil { invoke(validationPacket ? "approve-validation-once" : "enable-auto-paper") }
        if b === pause { invoke("pause-auto-paper") }
        if b === stop { invoke("stop-auto-paper") }
    }
    func invoke(_ action: String) {
        guard !busy else { return }
        busy = true
        for b in [enable,pause,stop,validationReview] { b.isEnabled = false }
        ceiling.isEditable=false
        let maxPrice=ceiling.stringValue
        let approving=(action=="enable-auto-paper" || action=="approve-validation-once")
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
                    resources.path,action] + (approving ? ["--review-ref",displayed] : []) + (action=="review-validation-once" ? ["--ceiling",maxPrice] : [])
                p.standardOutput = out; p.standardError = FileHandle.nullDevice; p.standardInput = input
                try p.run()
                if approving, let bytes = body { try input.fileHandleForWriting.write(contentsOf: bytes) }
                input.fileHandleForWriting.closeFile()
                let data = out.fileHandleForReading.readDataToEndOfFile(); p.waitUntilExit()
                guard p.terminationStatus == 0, let row = try JSONSerialization.jsonObject(with:data) as? [String:Any] else {
                    throw NSError(domain:"Local service",code:1)
                }
                if action == "review-auto-paper", let b = row["policy"] as? [String:Any], let r = row["ref"] as? String {
                    packet = try JSONSerialization.data(withJSONObject:b,options:[.sortedKeys,.prettyPrinted])
                    hash = r; message = "Account …7e7f · One ranked share alongside the protected SPY share. Planned risk: ranked ≤ $10, SPY + ranked ≤ $16.44; including AAPL ≤ $33.12. No SPY order changes authorized. Review all terms below."
                } else if action=="review-validation-once", let b=row["terms"] as? [String:Any], let r=row["ref"] as? String {
                    packet=try JSONSerialization.data(withJSONObject:b,options:[.sortedKeys,.prettyPrinted]); hash=r
                    message="Execution test ONLY. Review account, date, one share, exact limit, stop, target and risks. Natural exit may take multiple sessions."
                } else if action=="approve-validation-once" && (row["validationConsent"] as? String)==displayed {
                    message="Recorded the separate one-attempt Paper test consent."
                } else if action == "enable-auto-paper" && (row["pendingConsent"] as? String) == displayed {
                    message = "Consent recorded. Qualification is required before entries."
                } else if action == "pause-auto-paper" || action == "stop-auto-paper" {
                    message = "Control transaction committed."
                } else { message = "Unexpected receipt. Check automation status." }
            } catch { message = "Control result unconfirmed. Check local service status before retrying." }
            let result = (packet,hash,message)
            DispatchQueue.main.async {
                self.busy = false; self.reviewed = result.0; self.ref = result.1
                self.enable.isEnabled = result.0 != nil; self.pause.isEnabled = true; self.stop.isEnabled = true
                self.validationReview.isEnabled=true; self.validationPacket=(action=="review-validation-once" && result.0 != nil)
                self.ceiling.isEditable = !self.validationPacket
                self.enable.title = self.validationPacket ? "Approve exact one-share GILD test" : "Enable Auto Paper"
                self.status.stringValue = result.2
                if let b = result.0 { self.policy.string = String(decoding:b,as:UTF8.self) }
            }
        }
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}
let app = NSApplication.shared, panel = RankedPanel()
app.setActivationPolicy(.regular); app.delegate = panel; app.run()
