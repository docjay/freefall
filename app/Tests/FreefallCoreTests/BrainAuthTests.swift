import Foundation
import Testing
@testable import FreefallCore

struct BrainAuthTests {
    static let secret = Data(0..<32)
    static let challenge = String(repeating: "a1", count: 32)
    // freefall.server.brain_proof(bytes(range(32)), "a1" * 32): both sides must agree.
    static let pythonProof = "d0c6b048a928c623dff1bfa4eaaab885ae9ef110011b5029254dc98517d4f2f1"

    @Test func proofMatchesTheBrain() {
        #expect(BrainAuth.proof(secret: Self.secret, challenge: Self.challenge) == Self.pythonProof)
        #expect(BrainAuth.verify(proof: Self.pythonProof, secret: Self.secret, challenge: Self.challenge))
        #expect(BrainAuth.verify(proof: Self.pythonProof.uppercased(), secret: Self.secret, challenge: Self.challenge))
    }

    @Test func anythingElseFails() {
        let other = Data(repeating: 7, count: 32)
        for bad in [nil, "", "zz", String(Self.pythonProof.dropLast()), String(Self.pythonProof.dropLast()) + "g",
                    BrainAuth.proof(secret: other, challenge: Self.challenge),
                    BrainAuth.proof(secret: Self.secret, challenge: "b2" + Self.challenge.dropFirst(2))] {
            #expect(!BrainAuth.verify(proof: bad, secret: Self.secret, challenge: Self.challenge), "\(bad ?? "nil")")
        }
    }

    @Test func secretsAndChallengesAreFreshAndLong() {
        #expect(BrainAuth.newSecret().count == 32 && BrainAuth.newSecret() != BrainAuth.newSecret())
        let c = BrainAuth.newChallenge()
        #expect(c.count == 64 && c.allSatisfy(\.isHexDigit) && c != BrainAuth.newChallenge())
    }
}
