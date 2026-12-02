import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import aster_sign as s  # noqa: E402

# Signatures from viem 2.21.54 (`privateKeyToAccount(KEY).signTypedData`) for the same inputs.
KEY = "0x4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"
ADDRESS = "0x2c7536E3605D9C16a7a3D7b1898e529396a65c23"
MSG = "symbol=BTCUSDT&side=BUY&nonce=1764577000000000&user=0xabc&signer=0xdef"
VIEM = {
    "msg1666": "0x38641fec156ee60839bfd18f5b6d0967c1049801b5ed34ce89b37810bb2aa1b630d2bd901d088b41b56aabed751f279daa637e4cc0e0fadc00211520c72c1e671b",
    "withdraw": "0xe697e3bbb1381ee00545fae5dfaaf24e74781735f84da0fdb5422b65c5738bb362eedf7a0ac332dfea63152b834747e915f627299aae7af6dd0da308f08a0bdd1c",
    "approve": "0x9f3ec313c6ed0a13b5485a356d486844ec34b172ae15ac9dec9fc15cb6759daa5307e017030e7290fcafb26b3e58dc73e0edda56be8a01a4a89339c655c989df1c",
}
WITHDRAW_FIELDS = [("type", "string"), ("destination", "address"), ("destination Chain", "string"), ("token", "string"),
                   ("amount", "string"), ("fee", "string"), ("nonce", "uint256"), ("aster chain", "string")]
APPROVE_FIELDS = [("AgentName", "string"), ("AgentAddress", "string"), ("IpWhitelist", "string"), ("Expired", "uint256"),
                  ("CanSpotTrade", "bool"), ("CanPerpTrade", "bool"), ("CanWithdraw", "bool"), ("AsterChain", "string"),
                  ("User", "string"), ("Nonce", "uint256")]


class SignTest(unittest.TestCase):
    def test_address(self):
        self.assertEqual(s.address_of(KEY), ADDRESS)

    def test_request_message_matches_viem(self):
        self.assertEqual(s.sign_digest(s.message_digest(MSG, 1666), KEY), VIEM["msg1666"])

    def test_withdraw_action_matches_viem(self):
        digest = s.typed_digest({"name": "Aster", "version": "1", "chainId": 56, "verifyingContract": s.ZERO_ADDRESS},
                                "Action", WITHDRAW_FIELDS,
                                {"type": "Withdraw", "destination": ADDRESS, "destination Chain": "BSC", "token": "USDT",
                                 "amount": "1", "fee": "0.11", "nonce": 1764577000000000, "aster chain": "Mainnet"})
        self.assertEqual(s.sign_digest(digest, KEY), VIEM["withdraw"])

    def test_approve_agent_matches_viem(self):
        digest = s.typed_digest(s.aster_domain(56), "ApproveAgent", APPROVE_FIELDS,
                                {"AgentName": "Butler", "AgentAddress": "0x1111111111111111111111111111111111111111",
                                 "IpWhitelist": "", "Expired": 1772000000000, "CanSpotTrade": False, "CanPerpTrade": True,
                                 "CanWithdraw": False, "AsterChain": "Mainnet", "User": ADDRESS, "Nonce": 1764577000000000})
        self.assertEqual(s.sign_digest(digest, KEY), VIEM["approve"])

    def test_recover_round_trip(self):
        key = s.new_key()
        digest = s.message_digest(MSG, 1666)
        self.assertEqual(s.recover(digest, s.sign_digest(digest, key)), s.address_of(key))

    def test_query_is_quote_plus_in_order(self):
        self.assertEqual(s.query([("b", "x y"), ("a", "1/2")]), "b=x+y&a=1%2F2")


if __name__ == "__main__":
    unittest.main()
