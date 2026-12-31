"""Inbound Slack: thread replies become follow-up investigations, reactions become feedback per fingerprint.

Requests are accepted only with a valid Slack signature (signing secret from the environment). Nothing here
calls Slack; outbound messages are rendered by the publishers.
"""
