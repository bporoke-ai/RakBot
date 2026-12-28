"""Read relay payloads with the installed client parsers."""
from core.bitstream import BitStream
from samp.interfaces import parse_json_payload as parse_interface_sync
from samp.parsers import RPCParser


def parse_show_dialog(payload):
    return RPCParser.show_dialog(BitStream(payload))
