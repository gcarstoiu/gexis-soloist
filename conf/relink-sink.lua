-- SPDX-License-Identifier: GPL-3.0-or-later
-- Gexis Spotify Soloist: the stream is linked again when the sink could not
-- start (Gexis ADR-0190, 2026-12-06). Soloist resumed while another source
-- still held the player's output: the sink's open failed (busy), the node and
-- its links went into error, and nothing played until a new stream made a new
-- link - WirePlumber's own retry, a Suspend a second later, fails on the old
-- link. Here the links into the sink are removed after its error and the
-- stream is linked anew until the output is free: every half second for the
-- first 5 s, then every 2 s, for 45 s in all (Plexamp lets the device go
-- 14 s after it is asked); not again until the sink has run.
-- Each try is logged with "the sink could not start", the first at once:
-- the plugin reads WirePlumber's lines and asks the player for its output
-- on it (ADR-0190 B19) - Soloist says it plays only once its sound runs.

lutils = require ("linking-utils")
log = Log.open_topic ("s-gexis")

local SINK = "soloist_out"
local QUICK_MS, QUICK_TRIES = 500, 10
local SLOW_MS, TRIES = 2000, 30

local tries = 0
local timer = nil

local function relink (source)
  local om = source:call ("get-object-manager", "session-item")
  local sink = om:lookup {
    type = "SiLinkable",
    Constraint { "node.name", "=", SINK },
  }
  if sink == nil then
    return
  end
  local removed = 0
  for silink in om:iterate { type = "SiLink" } do
    local out_id = tonumber (silink.properties ["out.item.id"])
    local in_id = tonumber (silink.properties ["in.item.id"])
    if in_id == sink.id then
      local flags = lutils:get_flags (out_id)
      flags.peer_id = nil
      flags.failed_peer_id = nil
      flags.failed_count = 0
      silink:remove ()
      removed = removed + 1
    end
  end
  if removed > 0 then
    log:notice ("the sink could not start; its stream linked again (" .. tries .. ")")
    source:call ("schedule-rescan", "linking")
  end
end

SimpleEventHook {
  name = "gexis/relink-sink",
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "node-state-changed" },
      Constraint { "node.name", "=", SINK },
    },
  },
  execute = function (event)
    local new_state = event:get_properties ()["event.subject.new-state"]
    if new_state == "running" then
      tries = 0
      return
    end
    if new_state ~= "error" or timer ~= nil then
      return
    end
    if tries >= TRIES then
      if tries == TRIES then
        log:warning ("the sink could not start; " .. TRIES .. " tries, no more until it runs")
        tries = tries + 1
      end
      return
    end
    tries = tries + 1
    if tries == 1 then
      log:notice ("the sink could not start; its stream to be linked again")
    end
    local source = event:get_source ()
    timer = Core.timeout_add (tries <= QUICK_TRIES and QUICK_MS or SLOW_MS, function ()
      timer = nil
      relink (source)
      return false
    end)
  end
}:register ()
