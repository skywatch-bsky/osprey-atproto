# Example rules for the asyncio worker.
#
# These use only stdlib UDFs, so they run with `osprey-async-cli run`
# (no plugins required).
Require(rule='rules/long_message.sml')
