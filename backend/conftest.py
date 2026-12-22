import sys
import os
import pytest

# Set MOCK=true globally for all tests before any modules are imported
os.environ["MOCK"] = "true"

# The mock authentication scheme needs the second, explicit opt-in as well
# (issue #162): MOCK=true alone must never be enough to install a scheme
# that authenticates without Entra. The test suite runs the mock scheme
# locally, exactly like a developer does on their own machine.
os.environ["ALLOW_INSECURE_MOCK_AUTH"] = "true"

# Add the project root directory to Python path
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))