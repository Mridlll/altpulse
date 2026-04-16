"""Allow running as: python -m altpulse"""
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from .run import main
main()
