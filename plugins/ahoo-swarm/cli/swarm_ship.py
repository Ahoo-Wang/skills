import sys; sys.dont_write_bytecode = True
import os

if sys.version_info < (3, 9):
    sys.exit("ahoo-swarm: error[config_invalid]: Python 3.9 or newer is needed")
# -I drops the directory of the script from the path, and nothing may be found before it.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from ahoo_swarm.ship_cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
