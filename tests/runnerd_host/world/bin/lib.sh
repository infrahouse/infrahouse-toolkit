# What the stand-ins share. The host's world is /world:
#
#   actions       what was done to the host, a line per call, in order
#   questions     what was only asked
#   fail          extended regular expressions: a call that matches one fails, and says so
#   hang          the same: such a call doesn't end by itself, and makes the file "hanging"
#   commits       runnerd's commits, oldest first: what a clone gets
#   looks         how often the host's slots were asked for in this run
#   after-look-N  a script that a test has run once the slots were asked for the Nth time
#   bucket        the keys of the pool's bucket
#   vms/          Multipass's VMs: a directory each, with a file "clean" once the VM has that snapshot

matches() { # matches <file> <call>
  [ -s "/world/$1" ] && grep -qE -f "/world/$1" <<< "$2"
}

goes_on() { # goes_on <call>: unless a test has it fail or hang
  if matches fail "$1"; then
    echo "stand-in: $1: made to fail" >&2
    exit 1
  fi
  if matches hang "$1"; then
    echo "stand-in: $1: made to hang"
    touch /world/hanging
    sleep 100000
  fi
}

action() { # action <call>
  echo "$1" >> /world/actions
  goes_on "$1"
}

question() { # question <call>
  echo "$1" >> /world/questions
  goes_on "$1"
}
