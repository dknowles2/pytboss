// Fake version of the WebSocket library that the PitBoss firmware uses.
//
// Also see: https://firmware.dansonscorp.com/lib_ws.js
//
// The fake firmware does not use WebSocket features. Thus, all functions
// here do nothing.

load("api_log.js");

let WS = {
    connect: function() {
        Log.info("WS.connect()");
    },
    send: function() {
        Log.send("WS.send()");
    }
};
