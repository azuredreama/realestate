"""Example of a script the listener runs for each new home. Replace it with your own.

The home's details arrive as JSON on standard input, and in the environment variables
MT_ID, MT_URL (the listing link), MT_ADDRESS, MT_SUBURB and MT_POSTCODE. Anything printed ends up in listener.log.
"""
import json, sys

home = json.load(sys.stdin)
print(f"New home on the watchlist: {home.get('url')} ({home.get('address') or 'address not known yet'})")
