"""Client library for Mongoose OS WiFi RPCs."""

from .exceptions import RPCError
from .transport import METHOD_NOT_FOUND_CODE, Transport


class WiFi:
    """Client library for Mongoose OS WiFi RPCs.

    This is a core service of Mongoose. Dansons did not write it, so it is not
    in the grill application. The data formats come from the `Mongoose
    documentation
    <https://mongoose-os.com/docs/mongoose-os/api/rpc/rpc-service-wifi.md>`_.

    This is different from the loader scan. `PitBoss.scan_wifi_networks()`
    uses `PBL.StartWifiScan`. Dansons wrote that RPC. It gives the same
    networks, but one field has a different name.
    """

    def __init__(self, conn: Transport) -> None:
        """Initializes the class.

        :param conn: Transport for the device.
        """
        self._conn = conn

    async def scan(self) -> list[dict]:
        """Returns the WiFi networks that the device can find.

        The RPC has no parameters. It returns a list. Each entry has `ssid`,
        `bssid`, `auth`, `channel` and `rssi`. The code returns the list with no
        changes, because we did not see a reply from a real grill.

        `auth` is a number: 0 is open, 1 is WEP, 2 is WPA-PSK, 3 is WPA2-PSK,
        4 is WPA/WPA2-PSK, and 5 is WPA2-Enterprise. Here the name is `auth`.
        In the loader's `PitBoss.get_wifi_scan_status()`, the name is
        `authMode`, because the loader uses the Mongoose JS function
        `Wifi.scan()`. The device and the networks are the same, but the field
        names are different.

        Returns an empty list if the device does not have this RPC. This looks
        the same as no networks. To tell them apart, use `PitBoss.list_rpcs()`.

        This call does not need a password. It only reads data. It does not
        change the connection of the device.
        """
        try:
            result = await self._conn.send_command("Wifi.Scan", {})
        except RPCError as ex:
            if ex.code == METHOD_NOT_FOUND_CODE:
                # Return an empty list, as the docstring says. Before this
                # fix, a device without this RPC raised an error.
                return []
            raise
        return result if isinstance(result, list) else []
