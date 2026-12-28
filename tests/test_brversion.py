import pathlib
import struct
import sys
import tempfile
import types
import urllib.request
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from helpers import check, summary
import brversion

raw = bytes.fromhex("874A8B6B020B06000000") + bytes([4]) + b"Nick"
patched = brversion.patch_join_bytes(raw, 1630, platform=1)
check("patch builds exact CBT2 Android header", patched[:10].hex().upper() == "864A8B6B015E06000000", patched[:10].hex())
check("patch writes build", struct.unpack_from("<I", patched, 5)[0] == 1630, patched.hex())
latest_header = brversion.build_join_header(brversion.CBT2_CLIENT_VERSION, platform=1)
check("latest observed CBT2 build is 1635", latest_header.hex().upper() == "864A8B6B016306000000", latest_header.hex())
check("patch keeps nick without extra bytes", patched[10:] == raw[10:], patched.hex())
check("short payload untouched", brversion.patch_join_bytes(b"\x01\x02", 1630) == b"\x01\x02")

old_cache = brversion.CACHE
_tmp = pathlib.Path(tempfile.mkdtemp())
brversion.CACHE = _tmp / "no_such_cache.txt"
try:
    brversion._cache_fresh = lambda: False

    class Boom:
        def __enter__(self):
            raise OSError("no net")

        def __exit__(self, *a):
            return False

    orig_urlopen = urllib.request.urlopen
    brversion.urllib.request.urlopen = lambda *a, **k: Boom()
    try:
        value = brversion.fetch_version()
        check("fallback to bundled 1635", value == 1635, value)

        class StaleResponse:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _size):
                return b"1630"

        brversion.urllib.request.urlopen = lambda *a, **k: StaleResponse()
        stale = brversion.fetch_version()
        check("reject stale remote 1630 build", stale == 1635, stale)
    finally:
        brversion.urllib.request.urlopen = orig_urlopen
finally:
    brversion.CACHE = old_cache

# Stale <1630 cache on disk must be ignored
stale_cache = _tmp / "stale_cache.txt"
stale_cache.write_text("1630")
brversion.CACHE = stale_cache
try:
    check("stale 1630 cache ignored", brversion._read_cache() is None, brversion._read_cache())
finally:
    brversion.CACHE = old_cache

hits = []
check("install skips regular 5125 servers", brversion.install("80.66.82.114", 5125, note=hits.append) is None and not hits)
check("endpoints exact", ("80.66.82.19", 7040) in brversion.VERSION_ENDPOINTS
      and ("80.66.82.19", 7030) in brversion.VERSION_ENDPOINTS
      and ("185.169.134.21", 5125) in brversion.VERSION_ENDPOINTS
      and ("185.169.134.20", 5125) in brversion.VERSION_ENDPOINTS
      and len(brversion.VERSION_ENDPOINTS) == 4)
check("non-5125 ports recognized as CBT endpoints", brversion.is_version_endpoint("80.66.82.19", 7030)
      and brversion.is_version_endpoint("80.66.82.99", 7050)
      and not brversion.is_version_endpoint("80.66.82.51", 5125))

brversion.VARIANT_COUNTER = _tmp / "counter.txt"
brversion.VARIANT_PIN = _tmp / "pin.txt"
brversion.OVERRIDE = _tmp / "override.txt"

# Old untagged pin files from earlier versions must be ignored cleanly
brversion.VARIANT_PIN.write_text("4")
idx1, pinned1 = brversion._next_variant()
idx2, pinned2 = brversion._next_variant()
check("variant starts on Android platform=1 and rotates", (idx1, idx2) == (0, 1) and not pinned1 and not pinned2, (idx1, idx2))

brversion._CURRENT_VARIANT["index"] = 0
brversion.pin_current_variant()
idx3, pinned3 = brversion._next_variant()
check("pinned variant reused", idx3 == 0 and pinned3, (idx3, idx3))

brversion.reject_current_variant()
idx4, pinned4 = brversion._next_variant()
check("reject unpins and advances to platform=2", not pinned4 and idx4 == 1, (idx4, idx4))

raw0 = bytes.fromhex("874A8B6B020B06000000") + bytes([8]) + b"Name_Sur"
t0 = brversion.build_variant(0, raw0, 1630)
check("v0 = Android CBT (platform=1)", t0[:10].hex().upper() == "864A8B6B015E06000000" and t0[10:] == b"\x08Name_Sur", t0.hex())

t1 = brversion.build_variant(1, raw0, 1630)
check("v1 = Platform 2", t1[:10].hex().upper() == "874A8B6B025E06000000" and t1[10:] == b"\x08Name_Sur", t1.hex())

check("override empty", brversion.override_value() is None)
brversion.set_override("1635")
check("override saved", brversion.override_value() == 1635, brversion.override_value())
brversion.set_override("auto")
check("override cleared", brversion.override_value() is None)

samp = types.ModuleType("samp")
packets = types.ModuleType("samp.packets")


class RPCConstants:
    CLIENT_JOIN = 67


class DummyRPCBuilder:
    payload_client_join = None


packets.RPC_BUILDERS = {"client_join": (67, lambda n, c=None: (b"", 0))}
packets.RPCConstants = RPCConstants
packets.RPCBuilder = DummyRPCBuilder
samp.packets = packets
engine_stubs = {"samp": samp, "samp.packets": packets}

brversion.VARIANT_COUNTER.unlink(missing_ok=True)
brversion.VARIANT_PIN.unlink(missing_ok=True)
brversion.set_override("1630")
notes = []
with patch.dict(sys.modules, engine_stubs):
    version = brversion.install("80.66.82.19", 7030, note=notes.append)
    rawj, bitlen = packets.RPC_BUILDERS["client_join"][1]("Test_RackBot")
check("install patches RPC_BUILDERS and RPCBuilder",
      version == 1630
      and DummyRPCBuilder.payload_client_join is not None
      and rawj.hex().upper().startswith("864A8B6B015E06000000")
      and rawj[10:] == b"\x0cTest_RackBot"
      and bitlen == len(rawj) * 8,
      (version, rawj.hex(), bitlen))
check("send note carries real hex", any("join отправлен (Test_RackBot)" in n and rawj.hex() in n for n in notes), notes)
brversion.set_override("auto")

# Capture the payload at the engine boundary, without opening a socket.
sent = []
core = types.ModuleType("core")
core.logger = Mock()
constants = types.ModuleType("samp.constants")
constants.RPC = RPCConstants
packets.PacketBuilder = types.SimpleNamespace(rpc=lambda rpc: rpc)
DummyRPCBuilder.create = staticmethod(lambda rid, data, bits: (rid, data, bits))
login = types.SimpleNamespace(nickname="Test_User", _server_challenge=None,
                              _sender=types.SimpleNamespace(send=lambda pkt, **kw: sent.append(pkt)))
with patch.dict(sys.modules, {**engine_stubs, "core": core, "samp.constants": constants}):
    build = brversion.attach_session_join(login, "192.0.2.1", 5125, game_mode="existing")
    other = types.SimpleNamespace(nickname="Other", _server_challenge=None, _sender=login._sender)
    brversion.attach_session_join(other, "192.0.2.2", 5125)
    login.send_rpc_client_join()
    expected = bytes.fromhex("864A8B6B026B06000000") + b"\x09Test_User"
    check("production password login matches the accepted build and nickname",
          build == 1643 and sent[-1] == (67, expected, 8 * len(expected)))
    other.send_rpc_client_join()
    check("login settings stay local to the session", sent[-1][1] == raw[:10] + b"\x05Other")
    login.nickname = "New_Name"
    login._server_challenge = 123456
    login.send_rpc_client_join()
    check("reconnect uses current session values",
          sent[-1][1] == struct.pack("<IBIB", 123456 ^ 0xFE1, 2, 1643, 0) + b"\x08New_Name")
    brversion.set_override("1635")
    try:
        slava = types.SimpleNamespace(nickname="Test_User", _server_challenge=None,
                                     _sender=login._sender)
        for retry in (False, True):
            build = brversion.attach_session_join(slava, "192.0.2.3", 5125,
                                                  game_mode="auto", force=retry)
            slava.send_rpc_client_join()
            check(f"auto and Slava test use the production build (retry={retry})",
                  build == 1643 and sent[-1] == (67, expected, 8 * len(expected))
                  and slava._br_variant_index is None)
        for mode in ("existing", "auto"):
            for ip, port in sorted(brversion.VERSION_ENDPOINTS | {("192.0.2.1", 7030)}):
                version = brversion.attach_session_join(other, ip, port, game_mode=mode,
                                                        variant_index=0)
                other.send_rpc_client_join()
                check(f"CBT keeps its own build for {mode} at {ip}:{port}",
                      version == 1635 and sent[-1][1][:10] == latest_header)
        slava.send_rpc_client_join()
        check("concurrent CBT session does not change Slava reconnect",
              sent[-1] == (67, expected, 8 * len(expected)))
    finally:
        brversion.set_override("auto")

summary()
