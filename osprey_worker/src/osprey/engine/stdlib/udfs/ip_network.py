from ipaddress import AddressValueError, IPv4Address, IPv6Address

from osprey.worker.lib.utils.ip_address import is_v4, is_v6

from ._prelude import ArgumentsBase, ExecutionContext, UDFBase
from .categories import UdfCategories


class Arguments(ArgumentsBase):
    ip: str


class IpNetwork(UDFBase[Arguments, str]):
    """Return the IPv4 address with its last octet set to zero, or the full IPv6 address.

    The IPv6 hextets use lowercase hexadecimal without leading zeroes.
    """

    category = UdfCategories.IP

    def execute(self, execution_context: ExecutionContext, arguments: Arguments) -> str:
        if is_v4(arguments.ip):
            ipv4_address = IPv4Address(arguments.ip)
            return str(ipv4_address).rsplit('.', 1)[0] + '.0'
        elif is_v6(arguments.ip):
            ipv6_address = IPv6Address(arguments.ip)
            return str(':'.join(format(int(x, 16), 'x') for x in ipv6_address.exploded.split(':')))
        else:
            raise AddressValueError()
