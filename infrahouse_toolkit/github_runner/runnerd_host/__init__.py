"""
A runnerd host: a GitHub Actions runner host that runs each job in a VM of its own, a "slot".

runnerd restores a slot's snapshot before each job. A host that boots an ordinary Ubuntu image has to make its slots
first: Multipass, runnerd, the firewall rules of the slots, the slot image and then the VMs. An image can also ship them
all. Either way, runnerd starts only on a host that has every slot, each with its snapshot.

:class:`~infrahouse_toolkit.github_runner.runnerd_host.runnerd_host.RunnerdHost` looks at the host, decides, and does
it, with:

* :class:`~infrahouse_toolkit.github_runner.runnerd_host.steps.HostSteps`: the steps, each with its limit and its guard;
* :class:`~infrahouse_toolkit.github_runner.runnerd_host.settings.HostSettings`: the settings file, checked;
* :class:`~infrahouse_toolkit.github_runner.runnerd_host.configs.RunnerdConfigs`: runnerd's configs, made from it;
* :class:`~infrahouse_toolkit.github_runner.runnerd_host.unit.SystemdUnit` and
  :class:`~infrahouse_toolkit.github_runner.runnerd_host.multipass.Multipass`: what the host has;
* :class:`~infrahouse_toolkit.github_runner.runnerd_host.start_record.StartRecord`: what the host remembers of runnerd's
  start, and :class:`~infrahouse_toolkit.github_runner.runnerd_host.drain.Drain`: whether it is terminating;
* :class:`~infrahouse_toolkit.github_runner.runnerd_host.commands.HostCommands`: how a command is run, and
  :class:`~infrahouse_toolkit.github_runner.runnerd_host.files.HostFiles`: how a file is written.

``ih-github runnerd-host`` is its command line.
"""
