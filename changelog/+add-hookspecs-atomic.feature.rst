``PluginManager.add_hookspecs()`` now accepts an ``atomic=True`` option which
installs all hook specifications of a namespace as one indivisible batch:
every specification is discovered and every already-registered hook
implementation is validated before anything is published, and a failure (for
example a hook which already has a specification, or an implementation which
does not match its specification) leaves the manager exactly as it was, ready
for a retry with a corrected namespace. Hook callers obtained before the
install, including subset callers, keep working and use the new
specifications for subsequent calls.
