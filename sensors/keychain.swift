// 读取一个通用密码项并输出到 stdout。用法：memlog-keychain <service>
import Foundation
import Security

let args = CommandLine.arguments
guard args.count == 2 else {
    FileHandle.standardError.write("usage: memlog-keychain <service>\n".data(using: .utf8)!)
    exit(2)
}
let query: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: args[1],
    kSecReturnData as String: true,
    kSecMatchLimit as String: kSecMatchLimitOne,
]
var item: AnyObject?
let status = SecItemCopyMatching(query as CFDictionary, &item)
guard status == errSecSuccess, let data = item as? Data, let value = String(data: data, encoding: .utf8) else {
    FileHandle.standardError.write("keychain error \(status)\n".data(using: .utf8)!)
    exit(1)
}
print(value)
