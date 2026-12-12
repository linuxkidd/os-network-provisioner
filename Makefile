PLUGIN_NAME=		network-provisioner
PLUGIN_VERSION=		2.0.2
PLUGIN_COMMENT=		Automated Network Provisioner (VLAN, Interface, DHCP, Firewall)
PLUGIN_MAINTAINER=	linuxkidd@gmail.com
PLUGIN_WWW=		https://github.com/linuxkidd/os-network-provisioner
PLUGIN_LICENSE=		BSD2CLAUSE
# PHP and templates only: one package works on every OPNsense version and architecture.
PLUGIN_NO_ABI=		yes

.include "../../Mk/plugins.mk"
