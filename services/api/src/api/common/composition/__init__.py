"""The plug-in answers core's blocks give each other (port of src/lib/composition).

Each module is one hand-written, static answer to a contract another block declares: no lazy registration, no init
step, no event bus. A member calls a function its owner block already had, unchanged, with the arguments the caller
passed before the plug-in point existed. Members resolve their leaf through the owner module at call time
(`module.function`), so a test that replaces the leaf on its module sees the call. A leaf whose owner has not landed is
a PortStub in the owner's package (docs/port/manifest/stubs/platform.csv); the contract types are the owners' too.
"""
