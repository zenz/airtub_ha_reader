"""Airfit Airtub Partner integration."""

# pylint: disable=broad-except, global-statement, too-many-locals, too-many-statements, unused-argument, unused-variable, import-error

import asyncio
import logging
import socket
import struct
import binascii
import zlib
import json
from itertools import cycle
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_PASSWORD, CONF_MODE
import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from .const import DOMAIN, EVENT_NEW_DATA, UDP_GROUP, UDP_PORT, DEFAULT_DATA

_LOGGER = logging.getLogger(__name__)

MSG_TYPE = 4
ATTR_JSON_DATA = "cmd"
SERVICE_RECEIVE_JSON = "sender"
SERVICE_RECEIVE_JSON_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_JSON_DATA): cv.string,
    }
)

RETRY_MAX = 5
MSG_RECEIVED = False
SOCK = None


def xor_crypt(a: str, b: str):
    """XOR encode/decode."""
    return "".join(chr(ord(x) ^ ord(y)) for x, y in zip(a, cycle(b)))


def pack_data(msgtype: int, message: str, secret: str):
    """Encode data to send over UDP."""
    len_num = len(message)
    crypt_data = xor_crypt(message, secret).encode("ascii")
    crc = zlib.crc32(crypt_data).to_bytes(4, "little")

    # Simplified bytearray creation using struct.pack
    send_data = bytearray(struct.pack("BB2x", msgtype, len_num))
    send_data.extend(crc)
    send_data.extend(crypt_data)
    # send_data.extend(bytearray(180 - len_num))

    return bytes(send_data)


def unpack_data(data: bytes, secret: str):
    """Decode data received from UDP."""
    if len(data) != 0:
        msgtype, datalen = struct.unpack("BB2x", data[:4])
        crc1 = binascii.hexlify(data[4:8][::-1]).decode()
        realdata = data[8 : datalen + 8]
        crc2 = hex(zlib.crc32(realdata))[2:]
        realdata = xor_crypt(realdata.decode("ascii"), secret).encode("ascii")
        return msgtype, datalen, realdata, crc1, crc2
    return 0, 0, b"", "", ""


async def udp_listener(
    hass: HomeAssistant,
    multicast_group: str,
    multicast_port: int,
    secret: str,
    device: str,
):
    """Listen for UDP multicast messages."""
    global MSG_RECEIVED, SOCK
    SOCK = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    SOCK.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    SOCK.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    SOCK.bind(("0.0.0.0", multicast_port))
    mreq = struct.pack("=4sl", socket.inet_aton(multicast_group), socket.INADDR_ANY)
    SOCK.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    SOCK.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 10)
    SOCK.setblocking(False)

    loop = asyncio.get_running_loop()
    hass.states.async_set(f"{DOMAIN}.status", "waiting for data")

    while True:
        try:
            data, addr = await loop.sock_recvfrom(SOCK, 1024)
        except asyncio.CancelledError:
            raise
        except OSError as e:
            _LOGGER.error("Socket error: %s", e)
            await asyncio.sleep(1)  # Wait a bit before retrying in case of error
            continue

        if data:
            try:
                dataid, datalen, realdata, crc1, crc2 = unpack_data(data, secret)
                if crc1 == crc2 and device in realdata.decode("ascii", errors="ignore"):
                    data_content = realdata.decode("ascii", errors="ignore").replace(
                        f'"dev":"{device}",', ""
                    )
                    hass.data[DOMAIN]["ip"] = addr[0] if hass.data[DOMAIN].get("ip") != addr[0] else hass.data[DOMAIN]["ip"]
                    data_dict = json.loads(data_content)
                    if "rec" in data_dict:
                        MSG_RECEIVED = True
                        del data_dict["rec"]
                        hass.states.async_set(f"{DOMAIN}.status", "ready")
                    if "gas" in data_dict and data_dict["gas"] == 0:
                        data_dict["gas"] = 0.000001

                    # 合并而不是替换：某一帧缺少字段时保留默认值/上一帧的值，
                    # 否则基于 data 创建的实体会随着帧内容变化而消失。
                    hass.data[DOMAIN]["data_received"] = True
                    hass.data[DOMAIN].setdefault("data", {}).update(data_dict)
                    if "crt" in data_dict:
                        hass.bus.async_fire(EVENT_NEW_DATA)
            except Exception:
                # 单个坏包不能让监听循环退出，否则之后再也收不到数据，
                # 实体在重启后就不会被创建。
                _LOGGER.exception("AIRTUB: failed to process UDP frame")
        await asyncio.sleep(0)  # Yield control to the event loop


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Airtub UDP from a config entry."""
    multicast_group = UDP_GROUP
    multicast_port = UDP_PORT
    device = entry.data.get(CONF_DEVICE).lower()
    secret = entry.data.get(CONF_PASSWORD)
    mode = entry.options.get(CONF_MODE, entry.data.get(CONF_MODE, "auto"))

    async def handle_json_service(call):
        json_data = call.data.get(ATTR_JSON_DATA)
        remote_ip = hass.data[DOMAIN].get("ip")
        if remote_ip is None:
            return True
        try:
            parsed_data = json.loads(json_data)
            parsed_data.update({"tar": device, "dev": DOMAIN, "pwr": 5})

            hass.states.async_set(f"{DOMAIN}.status", "busy")
            loop = asyncio.get_running_loop()
            retry = 0
            MSG_RECEIVED = False
            while not MSG_RECEIVED and retry < RETRY_MAX:
                parsed_data["try"] = retry
                retry += 1
                encrypted_data = pack_data(
                    MSG_TYPE, json.dumps(parsed_data, separators=(",", ":")), secret
                )
                await asyncio.sleep(1)  # 延时1秒
                await loop.sock_sendto(SOCK, encrypted_data, (remote_ip, multicast_port))
            hass.states.async_set(f"{DOMAIN}.status", "ready")
        except (OSError, socket.gaierror) as e:
            _LOGGER.error("AIRTUB: Error occurred while sending data: %s", e)
        except json.JSONDecodeError as e:
            _LOGGER.warning("AIRTUB: Error decoding JSON: %s", e)
            hass.states.async_set(f"{DOMAIN}.status", "error")

    try:
        hass.data.setdefault(DOMAIN, {})
        hass.data[DOMAIN].update({
            "device": device,
            "mode": mode,
            "ip": None,
            "data_received": False,
            "event_unsubs": [],
            "data": dict(DEFAULT_DATA),
        })

        udp_listen_task = hass.loop.create_task(
            udp_listener(hass, multicast_group, multicast_port, secret, device)
        )
        hass.data[DOMAIN]["udp_listen_task"] = udp_listen_task

        hass.services.async_register(
            DOMAIN, SERVICE_RECEIVE_JSON, handle_json_service, schema=SERVICE_RECEIVE_JSON_SCHEMA
        )

        # 立即建立实体，而不是等第一帧数据到达。
        # 延迟到收到数据后才 forward，等于把“实体是否存在”绑在 UDP 数据上：
        # 组播收不到或监听任务异常时，重启后所有实体都会消失。
        await hass.config_entries.async_forward_entry_setups(entry, ["sensor", "climate"])

    except Exception as e:
        _LOGGER.error("Error during setup: %s", e)
        return False

    return True


async def async_unload_entry(hass, entry):
    """Unload Airtub UDP config entry."""
    global SOCK

    domain_data = hass.data.get(DOMAIN, {})

    udp_listen_task = domain_data.get("udp_listen_task")
    if udp_listen_task is not None:
        udp_listen_task.cancel()  # 取消任务
        try:
            await udp_listen_task  # 确保任务完全取消
        except asyncio.CancelledError:
            _LOGGER.info("UDP listener task has been cancelled.")
        except Exception:
            _LOGGER.exception("UDP listener task failed")

    if SOCK is not None:
        SOCK.close()
        SOCK = None

    # 平台注册的事件监听器要一并取消，否则重新加载后旧监听器仍会触发。
    for unsub in domain_data.get("event_unsubs", []):
        unsub()
    domain_data["event_unsubs"] = []

    hass.services.async_remove(DOMAIN, SERVICE_RECEIVE_JSON)

    entity_id = f"{DOMAIN}.status"
    if hass.states.get(entity_id):
        hass.states.async_remove(entity_id)

    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, ["climate", "sensor"]
    )

    # If all platforms were successfully unloaded, remove the entry data.
    if unload_ok:
        hass.data.pop(DOMAIN, None)

    return unload_ok
