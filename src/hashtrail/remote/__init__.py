"""Scanning folders on another machine over SSH, without installing anything there.

    helper.py      the small program that runs on the other machine (standard library only)
    connection.py  starts it over ssh, and talks with it

File contents never travel over the network: the helper lists the folders and hashes the
files there, and sends back names, sizes and hashes. The catalog stays on this computer.
"""
