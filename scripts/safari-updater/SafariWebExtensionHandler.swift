@preconcurrency import Foundation
import SafariServices

final class SafariWebExtensionHandler: NSObject, NSExtensionRequestHandling {
    func beginRequest(with context: NSExtensionContext) {
        let item = context.inputItems.first as? NSExtensionItem
        let message = item?.userInfo?[SFExtensionMessageKey] as? [String: String]

        @Sendable func reply(_ value: [String: Any]) {
            let response = NSExtensionItem()
            response.userInfo = [SFExtensionMessageKey: value]
            context.completeRequest(returningItems: [response], completionHandler: nil)
        }

        guard let action = message?["action"], ["visit", "status"].contains(action),
              let port = Bundle.main.object(forInfoDictionaryKey: "MarginUpdatePort") as? Int,
              let token = Bundle.main.object(forInfoDictionaryKey: "MarginUpdateToken") as? String,
              let url = URL(string: "http://127.0.0.1:\(port)/\(action)") else {
            reply(["ok": false])
            return
        }

        var request = URLRequest(url: url, timeoutInterval: 3)
        request.httpMethod = action == "status" ? "GET" : "POST"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        URLSession.shared.dataTask(with: request) { data, response, _ in
            switch (response as? HTTPURLResponse)?.statusCode {
            case 204:
                reply(["ok": true])
            case 200:
                if let data, let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                    reply(value)
                } else {
                    reply(["ok": false])
                }
            default:
                reply(["ok": false])
            }
        }.resume()
    }
}
