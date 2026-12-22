Fake PitBoss Firmware
=====================

You can install the files in this directory (and the `mos.yml` file in the
parent directory) on an ESP32 board as a fake PitBoss firmware. Use it to
test the pytboss library without a grill or smoker.

The firmware (`init.js`) is a copy of the Dansons firmware that the grill
uses. To install it on an ESP32, use the tools from Mongoose OS
(http://www.mongoose-os.com). PitBoss devices use the same operating system.
The other files in this directory are fake versions of the libraries that the
firmware needs. They send back data that is almost the same as the data from
a PitBoss device.

Important files:

*   `api_uart.js` - A fake UART library. It acts like the microcontroller
    that connects to the UART pins of the ESP32 in a PitBoss device.
*   `lib_ws.js` - A fake WebSocket library. Its functions do nothing. The
    real library was written for the PitBoss firmware, and Mongoose OS does
    not include it. The fake firmware does not talk to the PitBoss cloud
    servers, so it does not need WebSocket support.
*   `../mos.yml` - A Mongoose OS configuration file. It sets up a base image
    and gets the necessary dependencies. This file must be in the top
    directory of the repository, because the VSCode plugin must find it
    there.
