"""Capability domain: provider resolution, task pins, recovery and built-in tools.

CapabilityResolver owns recall and exact reference lookup. CapabilityCache owns
task pins, and recovery restores committed references through the same resolver.
Assembler and the execution gateways depend on this package. TaskManager and
ExecutionRegistry own the lifecycle boundary for pin cleanup.
"""
