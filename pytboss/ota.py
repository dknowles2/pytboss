"""Client library for Mongoose OS OTA (over-the-air update) RPCs.

This is a core service of Mongoose. Dansons did not write it, so it is not in
the grill application. All the data formats here come from the `Mongoose
documentation
<https://mongoose-os.com/docs/mongoose-os/api/rpc/rpc-service-ota.md>`_. We
checked them with `RPC.List` and `RPC.Describe` on a PB1600PS1.

**The service is different on some grills.** Firmware version `16.x` (on the
PBC2, PBD, PBE, PBL2 and PBT boards) has `OTA.Start`, `OTA.BluetoothStart`,
`OTA.BluetoothFinalize`, and `OTA.LoaderBootstrap`. It does not have
`OTA.Update`, `Begin`, `Write`, `End`, `Commit` or `Revert`. These are the
opposite of the Mongoose RPCs. To find which set a grill has, use
`PitBoss.list_rpcs()`. Do not guess.

This is the most dangerous part of the library. A bad firmware image can make
a grill stop working fully. Use `commit_timeout` and `commit()` together, so
that you can recover the grill. See `update()`.
"""

from .transport import RPCResult, Transport, as_dict


class OTA:
    """Client library for Mongoose OS OTA RPCs.

    Also see: https://mongoose-os.com/docs/mongoose-os/api/rpc/rpc-service-ota.md
    """

    def __init__(self, conn: Transport) -> None:
        """Initializes the class.

        :param conn: Transport for the device.
        """
        self._conn = conn

    async def update(self, url: str, commit_timeout: int | None = None) -> RPCResult:
        """Downloads a firmware image and reboots with it.

        If you give `commit_timeout`, the device goes back to the previous
        image if you do not call `commit()` within that number of seconds.
        This prevents a bad image from making the grill stop working. But you
        must call `commit()`. If you set the timeout and do not call
        `commit()`, a good update is also removed.

        Returns the reply of the device with no changes. The documentation
        does not give a format for the reply, and we did not see a real grill
        do an update.

        :param url: URL of the firmware zip file to download.
        :param commit_timeout: The number of seconds to wait for `commit()`
            before the device goes back to the previous image. If you do not
            give it, the device does not go back automatically.
        """
        params: dict = {"url": url}
        if commit_timeout is not None:
            params["commit_timeout"] = commit_timeout
        return await self._conn.send_command("OTA.Update", params)

    async def start(self, url: str, commit_timeout: int | None = None) -> RPCResult:
        """Starts an update on a grill with ESP-IDF firmware.

        `OTA.Start` exists only on firmware version `16.x` (the PBC2, PBD,
        PBE, PBL2 and PBT boards). No Mongoose firmware has it, and
        `RPC.List` on a PB1600PS1 does not show it. Thus, on a grill with
        firmware `0.x`, this returns "name not found". For Mongoose grills,
        use `update()`.

        From version 2026.8.4 until this change, this was the only method to
        start an update. Its documentation said that it was the Mongoose
        method, but that was not correct.

        :param url: URL of the firmware image to download.
        :param commit_timeout: The number of seconds to wait for `commit()`
            before the device goes back to the previous image.
        """
        params: dict = {"url": url}
        if commit_timeout is not None:
            params["commit_timeout"] = commit_timeout
        return await self._conn.send_command("OTA.Start", params)

    async def commit(self) -> RPCResult:
        """Keeps the current image, and cancels the return to the previous image.

        Use this with `update(commit_timeout=...)`. If you do not call it,
        the device goes back to the previous image when the timer expires.
        This occurs also if the update downloaded and started correctly.
        """
        return await self._conn.send_command("OTA.Commit", {})

    async def revert(self) -> RPCResult:
        """Goes back to the previous image immediately. Does not wait for the timeout."""
        return await self._conn.send_command("OTA.Revert", {})

    async def create_snapshot(
        self, set_as_revert: bool | None = None, commit_timeout: int | None = None
    ) -> RPCResult:
        """Copies the current image into the slot that is not in use.

        :param set_as_revert: If True, the device goes back to this copy
            when it goes back to a previous image.
        :param commit_timeout: The number of seconds to wait for `commit()`
            before the device goes back to the copy.
        """
        params: dict = {}
        if set_as_revert is not None:
            params["set_as_revert"] = set_as_revert
        if commit_timeout is not None:
            params["commit_timeout"] = commit_timeout
        return await self._conn.send_command("OTA.CreateSnapshot", params)

    async def get_boot_state(self) -> dict:
        """Returns the image that is running, and if it is committed.

        Returns `active_slot`, `is_committed`, `revert_slot` and
        `commit_timeout`. If `is_committed` is false and `commit_timeout` is
        not zero, the device will go back to the previous image, because
        `commit()` was not called yet.

        This is a fast read that does not need a password. It is the direct
        method to find if an update was installed. Do not use `get_status()`
        for this.
        """
        return as_dict(await self._conn.send_command("OTA.GetBootState", {}))

    async def get_status(self) -> dict:
        """Returns the current OTA update status.

        This is the reply from a PB1600PS1 with firmware 0.5.7::

            {"state": 0, "message": "idle", "is_committed": true,
             "progress_percent": 0, "commit_timeout": 0, "partition": 0}

        `state` is an int, not a string. The text for people is in `message`,
        not in `msg`. The progress is in `progress_percent`. Before version
        2026.8.4, the documentation was not correct. It was written from the
        service name, not from a real reply.
        """
        return as_dict(await self._conn.send_command("OTA.Status", {}))

    async def bluetooth_start(self) -> RPCResult:
        """Starts a Bluetooth LE OTA firmware update session (`OTA.BluetoothStart`).

        Available on ESP-IDF firmware (`16.x`).
        """
        return await self._conn.send_command("OTA.BluetoothStart", {})

    async def bluetooth_finalize(self, sign_r: str, sign_s: str) -> RPCResult:
        """Finalizes a Bluetooth LE OTA update with its ECDSA signature.

        Available on ESP-IDF firmware (`16.x`).

        :param sign_r: ECDSA signature `r` component as a hex string.
        :param sign_s: ECDSA signature `s` component as a hex string.
        """
        return await self._conn.send_command(
            "OTA.BluetoothFinalize", {"sign_r": sign_r, "sign_s": sign_s}
        )

    async def loader_bootstrap(
        self, filename: str, sign_r: str, sign_s: str
    ) -> RPCResult:
        """Bootstraps the PitBoss Loader image (`OTA.LoaderBootstrap`).

        Available on ESP-IDF firmware (`16.x`). **Warning:** Flashing an
        invalid or mismatched loader image can render the WiFi module
        unresponsive.

        :param filename: Firmware image filename on the device.
        :param sign_r: ECDSA signature `r` component as a hex string.
        :param sign_s: ECDSA signature `s` component as a hex string.
        """
        return await self._conn.send_command(
            "OTA.LoaderBootstrap",
            {"filename": filename, "sign_r": sign_r, "sign_s": sign_s},
        )
