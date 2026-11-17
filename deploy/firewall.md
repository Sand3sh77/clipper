# Firewall

UFW default-denies INPUT, so the OpenShorts containers need one rule to reach
the Claude bridge on the host:

    ufw allow in on br-openshorts from 10.231.0.0/24 to 10.231.0.1 port 8790 proto tcp comment 'openshorts -> claude bridge'
