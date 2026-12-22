"""Delegated refund demo: reporting agent -> gateway -> billing agent -> mock billing service.

Everything here is a fixture (ADR 0009): test issuer, test sign-in, mock ledger. No component
can reach a real payment system. See docs/refund-demo.md.
"""
