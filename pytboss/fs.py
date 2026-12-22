"""Client library for Mongoose OS filesystem RPCs."""

from base64 import b64decode, b64encode

from .transport import RPCResult, Transport, as_dict


class FileSystem:
    """Client library for Mongoose OS filesystem RPCs.

    Also see: https://mongoose-os.com/docs/mongoose-os/api/rpc/rpc-service-fs.md
    """

    def __init__(self, conn: Transport) -> None:
        """Initializes the class.

        :param conn: Transport for the device.
        """
        self._conn = conn

    async def get_file_list(self) -> RPCResult:
        """Lists the files on the filesystem of the device."""
        return await self._conn.send_command("FS.List", {})

    async def get_file_content(self, filename: str) -> str:
        """Reads all the text in a file on the device, and returns it.

        :param filename: Path of the file to read.
        """
        length = 512
        offset = 0
        content = bytearray()
        while True:
            resp = as_dict(
                await self._conn.send_command(
                    "FS.Get", {"filename": filename, "offset": offset, "len": length}
                )
            )
            chunk = b64decode(resp.get("data", ""))
            if not chunk:
                # The device sent no data, so it will not send more. If the code
                # continued, it would request the same offset forever when `left`
                # is not zero.
                break
            content += chunk
            # Increase the offset by the size of the data that arrived, not
            # by the size that the code requested. The device can send less
            # data, because the RPC message size limits the reply. This limit
            # is configurable, and on some devices it is smaller than the
            # requested size. If the code used the requested size, data
            # would be missing from the middle of the file, and the read
            # would not show an error.
            offset += len(chunk)
            if resp.get("left") == 0:
                break
        # Decode all the data at one time. If a multi-byte character is
        # split between two chunks, each part is not valid UTF-8.
        return content.decode("utf-8")

    async def set_file_content(
        self, filename: str, data: str | bytes, append: bool
    ) -> RPCResult:
        """Writes content to a file on the device.

        The code encodes `data` as base64 before it sends it, because the RPC
        needs base64. The device gives the type of the parameter as `%V`. In
        Mongoose, `%V` means binary data encoded as base64. The plain string
        parameter uses `%Q`::

            FS.Put  {filename: %Q, offset: %ld, data: %V, append: %B}

        `get_file_content()` decodes the same encoding when it reads a file.

        :param filename: Path of the file to write.
        :param data: The content to write. Text is encoded as UTF-8.
        :param append: If True, adds the data to the end of the file. If
            False, replaces the file.
        """
        raw = data.encode("utf-8") if isinstance(data, str) else data
        return await self._conn.send_command(
            "FS.Put",
            {
                "filename": filename,
                "data": b64encode(raw).decode("ascii"),
                "append": append,
            },
        )

    async def rename_file(self, src: str, dst: str) -> RPCResult:
        """Renames a file on the device.

        :param src: The current filename.
        :param dst: New filename.
        """
        return await self._conn.send_command("FS.Rename", {"src": src, "dst": dst})

    async def delete_file(self, filename: str) -> RPCResult:
        """Deletes a file from the device.

        :param filename: Path of the file to delete.
        """
        return await self._conn.send_command("FS.Remove", {"filename": filename})
