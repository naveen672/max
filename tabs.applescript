-- usage: osascript tabs.applescript <browser> <host> <url or "">
-- Finds a tab whose URL contains <host>, brings it to the front and (if url given) loads url in it.
on run argv
	set br to item 1 of argv
	set targetHost to item 2 of argv
	set newURL to item 3 of argv
	if br is "Google Chrome" then
		tell application "Google Chrome"
			if (count of windows) is 0 then return "none"
			repeat with w in windows
				set i to 0
				repeat with t in tabs of w
					set i to i + 1
					if (URL of t) contains targetHost then
						set active tab index of w to i
						set index of w to 1
						if newURL is not "" then set URL of t to newURL
						activate
						return "reused"
					end if
				end repeat
			end repeat
		end tell
	else if br is "Safari" then
		tell application "Safari"
			if (count of windows) is 0 then return "none"
			repeat with w in windows
				repeat with t in tabs of w
					if (URL of t) contains targetHost then
						set current tab of w to t
						set index of w to 1
						if newURL is not "" then set URL of t to newURL
						activate
						return "reused"
					end if
				end repeat
			end repeat
		end tell
	end if
	return "none"
end run
