import CryptoKit
import Foundation

/// How the app tells the brain it started from any other program on the brain
/// port. The app writes a per-launch secret to that brain's stdin (only the
/// child can read it), sends a fresh challenge with every WebSocket handshake,
/// and sends nothing until the reply carries this HMAC of it.
public enum BrainAuth {
    public static let challengeHeader = "X-Freefall-Challenge"
    public static let proofHeader = "X-Freefall-Proof"
    static let label = Data("freefall brain proof v1\n".utf8)

    public static func newSecret() -> Data { SymmetricKey(size: .bits256).withUnsafeBytes { Data($0) } }

    public static func newChallenge() -> String { hex(SymmetricKey(size: .bits256).withUnsafeBytes { Data($0) }) }

    public static func hex(_ d: Data) -> String { d.map { String(format: "%02x", $0) }.joined() }

    public static func proof(secret: Data, challenge: String) -> String {
        hex(Data(HMAC<SHA256>.authenticationCode(for: label + Data(challenge.utf8), using: SymmetricKey(data: secret))))
    }

    /// Constant time; nil or malformed proofs fail.
    public static func verify(proof: String?, secret: Data, challenge: String) -> Bool {
        guard let proof, proof.count == 64, let mac = unhex(proof) else { return false }
        return HMAC<SHA256>.isValidAuthenticationCode(mac, authenticating: label + Data(challenge.utf8),
                                                      using: SymmetricKey(data: secret))
    }

    static func unhex(_ s: String) -> Data? {
        var out = Data()
        var it = s.utf8.makeIterator()
        while let a = it.next() {
            guard let b = it.next(), let hi = nibble(a), let lo = nibble(b) else { return nil }
            out.append(hi << 4 | lo)
        }
        return out
    }

    static func nibble(_ c: UInt8) -> UInt8? {
        switch c {
        case 48...57: return c - 48
        case 97...102: return c - 87
        case 65...70: return c - 55
        default: return nil
        }
    }
}
