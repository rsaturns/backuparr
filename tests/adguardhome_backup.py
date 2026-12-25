"""AdGuard Home's files and API answers as the lab's throwaway installs gave
them (#294, 2026-12-16), for the driver's and the archive check's tests:
AdGuardHome.yaml of v1.0.2 (schema_version 35) and v0.107.68 (31), set up
through its setup API with a local list, rules, a rewrite, a client, DHCP
settings (off) and a static lease, protection paused for 10 minutes; and
each answer of the routes the API method reads, from v1.0.2 and v0.107.68.
The password hash is a stand-in."""
import json
import zipfile

SETTINGS_V1_0_2 = """\
http:
  doh:
    routes:
      - GET /dns-query
      - POST /dns-query
      - GET /dns-query/{ClientID}
      - POST /dns-query/{ClientID}
    insecure_enabled: false
  pprof:
    port: 6060
    enabled: false
  address: 0.0.0.0:3000
  session_ttl: 30d
users:
  - name: backuparr
    password: $2a$10$xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
auth_attempts: 5
block_auth_min: 15
http_proxy: ""
language: ""
theme: auto
dns:
  edns_client_subnet:
    custom_ip: ""
    enabled: false
    use_custom: false
  pending_requests:
    enabled: true
  ipset_file: ""
  upstream_dns_file: ""
  upstream_mode: load_balance
  bind_hosts:
    - 0.0.0.0
  ratelimit_whitelist: []
  dns64_prefixes: []
  private_networks: []
  trusted_proxies:
    - 127.0.0.0/8
    - ::1/128
  allowed_clients: []
  blocked_hosts:
    - version.bind
    - id.server
    - hostname.bind
  bogus_nxdomain: []
  bootstrap_dns:
    - 1.0.0.1
    - 1.1.1.1
    - 2606:4700:4700::1001
    - 2606:4700:4700::1111
  disallowed_clients: []
  fallback_dns: []
  ipset: []
  local_ptr_upstreams: []
  upstream_dns:
    - https://cloudflare-dns.com/dns-query
  cache_optimistic_answer_ttl: 30s
  cache_optimistic_max_age: 12h
  fastest_timeout: 1s
  upstream_timeout: 10s
  max_goroutines: 300
  ratelimit_subnet_len_ipv4: 24
  ratelimit_subnet_len_ipv6: 56
  cache_ttl_max: 0
  cache_ttl_min: 0
  cache_size: 4194304
  ratelimit: 20
  port: 53
  aaaa_disabled: false
  anonymize_client_ip: false
  bootstrap_prefer_ipv6: false
  cache_enabled: true
  cache_optimistic: false
  enable_dnssec: true
  handle_ddr: true
  hostsfile_enabled: true
  refuse_any: true
  serve_http3: false
  serve_plain_dns: true
  use_dns64: false
  use_http3_upstreams: false
  use_private_ptr_resolvers: false
tls:
  enabled: false
  server_name: ""
  force_https: false
  port_https: 443
  port_dns_over_tls: 853
  port_dns_over_quic: 853
  port_dnscrypt: 0
  dnscrypt_config_file: ""
  certificate_chain: ""
  private_key: ""
  certificate_path: ""
  private_key_path: ""
  strict_sni_check: false
querylog:
  dir_path: ""
  ignored: []
  interval: 90d
  size_memory: 1000
  enabled: true
  file_enabled: true
  ignored_enabled: false
statistics:
  dir_path: ""
  ignored: []
  interval: 1d
  enabled: true
  ignored_enabled: false
filters:
  - enabled: true
    url: https://adguardteam.github.io/HostlistsRegistry/assets/filter_1.txt
    name: AdGuard DNS filter
    id: 1
  - enabled: false
    url: https://adguardteam.github.io/HostlistsRegistry/assets/filter_2.txt
    name: AdAway Default Blocklist
    id: 2
  - enabled: true
    url: /opt/adguardhome/work/userfilters/local.txt
    name: Local list
    id: 1797474574
whitelist_filters: []
user_rules:
  - '||ads.example^'
  - '@@||ok.example^'
dhcp:
  dhcpv4:
    gateway_ip: 172.31.94.1
    range_start: 172.31.94.100
    range_end: 172.31.94.110
    subnet_mask: 255.255.255.0
    options: []
    icmp_timeout_msec: 1000
    lease_duration: 86400
  dhcpv6:
    range_start: ""
    lease_duration: 0
    ra_slaac_only: false
    ra_allow_slaac: false
  interface_name: eth0
  local_domain_name: lan
  enabled: false
filtering:
  blocking_ipv4: ""
  blocking_ipv6: ""
  blocked_services:
    schedule:
      time_zone: UTC
    ids: []
  protection_disabled_until: 2026-12-17T02:39:35.099338928Z
  safe_search:
    enabled: false
    bing: true
    duckduckgo: true
    ecosia: true
    google: true
    pixabay: true
    yandex: true
    youtube: true
  blocking_mode: default
  parental_block_host: family-block.dns.adguard.com
  safebrowsing_block_host: standard-block.dns.adguard.com
  rewrites:
    - domain: nas.lan
      answer: 192.0.2.10
      enabled: true
  safe_fs_patterns:
    - /opt/adguardhome/work/userfilters/*
  max_http_size: 256MB
  safebrowsing_cache_size: 1048576
  safesearch_cache_size: 1048576
  parental_cache_size: 1048576
  cache_time: 30
  filters_update_interval: 24
  blocked_response_ttl: 10
  filtering_enabled: true
  rewrites_enabled: true
  parental_enabled: false
  safebrowsing_enabled: false
  protection_enabled: false
clients:
  runtime_sources:
    arp: true
    dhcp: true
    hosts: true
    rdns: true
    whois: true
  persistent:
    - blocked_services:
        schedule:
          time_zone: UTC
        ids: []
      safe_search:
        enabled: false
        bing: false
        duckduckgo: false
        ecosia: false
        google: false
        pixabay: false
        yandex: false
        youtube: false
      name: tv
      ids:
        - 192.0.2.50
      tags:
        - device_tv
      upstreams: []
      uid: 01a281d5-6250-76de-a322-bbbec5425ed7
      upstreams_cache_size: 0B
      filtering_enabled: false
      ignore_querylog: false
      ignore_statistics: false
      parental_enabled: false
      safebrowsing_enabled: false
      upstreams_cache_enabled: false
      use_global_blocked_services: true
      use_global_settings: true
log:
  file: ""
  max_age: 3
  max_backups: 0
  max_size: 100
  compress: false
  enabled: true
  local_time: false
  verbose: false
os:
  group: ""
  user: ""
  rlimit_nofile: 0
schema_version: 35
"""

SETTINGS_V0_107_68 = """\
http:
  pprof:
    port: 6060
    enabled: false
  address: 0.0.0.0:3000
  session_ttl: 720h
users:
  - name: backuparr
    password: $2a$10$xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
auth_attempts: 5
block_auth_min: 15
http_proxy: ""
language: ""
theme: auto
dns:
  bind_hosts:
    - 0.0.0.0
  port: 53
  anonymize_client_ip: false
  ratelimit: 20
  ratelimit_subnet_len_ipv4: 24
  ratelimit_subnet_len_ipv6: 56
  ratelimit_whitelist: []
  refuse_any: true
  upstream_dns:
    - https://dns10.quad9.net/dns-query
  upstream_dns_file: ""
  bootstrap_dns:
    - 9.9.9.10
    - 149.112.112.10
    - 2620:fe::10
    - 2620:fe::fe:10
  fallback_dns: []
  upstream_mode: load_balance
  fastest_timeout: 1s
  allowed_clients: []
  disallowed_clients: []
  blocked_hosts:
    - version.bind
    - id.server
    - hostname.bind
  trusted_proxies:
    - 127.0.0.0/8
    - ::1/128
  cache_enabled: true
  cache_size: 4194304
  cache_ttl_min: 0
  cache_ttl_max: 0
  cache_optimistic: false
  bogus_nxdomain: []
  aaaa_disabled: false
  enable_dnssec: false
  edns_client_subnet:
    custom_ip: ""
    enabled: false
    use_custom: false
  max_goroutines: 300
  handle_ddr: true
  ipset: []
  ipset_file: ""
  bootstrap_prefer_ipv6: false
  upstream_timeout: 10s
  private_networks: []
  use_private_ptr_resolvers: false
  local_ptr_upstreams: []
  use_dns64: false
  dns64_prefixes: []
  serve_http3: false
  use_http3_upstreams: false
  serve_plain_dns: true
  hostsfile_enabled: true
  pending_requests:
    enabled: true
tls:
  enabled: false
  server_name: ""
  force_https: false
  port_https: 443
  port_dns_over_tls: 853
  port_dns_over_quic: 853
  port_dnscrypt: 0
  dnscrypt_config_file: ""
  allow_unencrypted_doh: false
  certificate_chain: ""
  private_key: ""
  certificate_path: ""
  private_key_path: ""
  strict_sni_check: false
querylog:
  dir_path: ""
  ignored: []
  interval: 2160h
  size_memory: 1000
  enabled: true
  file_enabled: true
statistics:
  dir_path: ""
  ignored: []
  interval: 24h
  enabled: true
filters:
  - enabled: true
    url: https://adguardteam.github.io/HostlistsRegistry/assets/filter_1.txt
    name: AdGuard DNS filter
    id: 1
  - enabled: false
    url: https://adguardteam.github.io/HostlistsRegistry/assets/filter_2.txt
    name: AdAway Default Blocklist
    id: 2
  - enabled: true
    url: /opt/adguardhome/work/userfilters/local.txt
    name: Local list
    id: 1797474582
whitelist_filters: []
user_rules:
  - '||ads.example^'
  - '@@||ok.example^'
dhcp:
  enabled: false
  interface_name: eth0
  local_domain_name: lan
  dhcpv4:
    gateway_ip: 172.31.94.1
    subnet_mask: 255.255.255.0
    range_start: 172.31.94.100
    range_end: 172.31.94.110
    lease_duration: 86400
    icmp_timeout_msec: 1000
    options: []
  dhcpv6:
    range_start: ""
    lease_duration: 0
    ra_slaac_only: false
    ra_allow_slaac: false
filtering:
  blocking_ipv4: ""
  blocking_ipv6: ""
  blocked_services:
    schedule:
      time_zone: UTC
    ids: []
  protection_disabled_until: 2026-12-17T02:39:43.062481261Z
  safe_search:
    enabled: false
    bing: true
    duckduckgo: true
    ecosia: true
    google: true
    pixabay: true
    yandex: true
    youtube: true
  blocking_mode: default
  parental_block_host: family-block.dns.adguard.com
  safebrowsing_block_host: standard-block.dns.adguard.com
  rewrites:
    - domain: nas.lan
      answer: 192.0.2.10
      enabled: true
  safe_fs_patterns:
    - /opt/adguardhome/work/userfilters/*
  safebrowsing_cache_size: 1048576
  safesearch_cache_size: 1048576
  parental_cache_size: 1048576
  cache_time: 30
  filters_update_interval: 24
  blocked_response_ttl: 10
  filtering_enabled: true
  rewrites_enabled: true
  parental_enabled: false
  safebrowsing_enabled: false
  protection_enabled: false
clients:
  runtime_sources:
    whois: true
    arp: true
    rdns: true
    dhcp: true
    hosts: true
  persistent:
    - safe_search:
        enabled: false
        bing: false
        duckduckgo: false
        ecosia: false
        google: false
        pixabay: false
        yandex: false
        youtube: false
      blocked_services:
        schedule:
          time_zone: UTC
        ids: []
      name: tv
      ids:
        - 192.0.2.50
      tags:
        - device_tv
      upstreams: []
      uid: 01a281d5-8166-7e51-9c6d-587c7b444112
      upstreams_cache_size: 0
      upstreams_cache_enabled: false
      use_global_settings: true
      filtering_enabled: false
      parental_enabled: false
      safebrowsing_enabled: false
      use_global_blocked_services: true
      ignore_querylog: false
      ignore_statistics: false
log:
  enabled: true
  file: ""
  max_backups: 0
  max_size: 100
  max_age: 3
  compress: false
  local_time: false
  verbose: false
os:
  group: ""
  user: ""
  rlimit_nofile: 0
schema_version: 31
"""

API_V1_0_2 = json.loads('{"status":{"version":"v1.0.2","language":"","dns_addresses":["127.0.0.1","::1","172.31.94.2"],"dns_port":53,"http_port":3000,"protection_disabled_duration":598942,"start_time":1797474573701.895,"protection_enabled":false,"dhcp_available":true,"running":true},"profile":{"name":"backuparr","language":"","theme":"auto"},"dns":{"upstream_dns":["https://cloudflare-dns.com/dns-query"],"upstream_dns_file":"","bootstrap_dns":["1.0.0.1","1.1.1.1","2606:4700:4700::1001","2606:4700:4700::1111"],"fallback_dns":[],"protection_enabled":false,"ratelimit":20,"ratelimit_subnet_len_ipv4":24,"ratelimit_subnet_len_ipv6":56,"upstream_timeout":10,"ratelimit_whitelist":[],"blocking_mode":"default","edns_cs_enabled":false,"edns_cs_use_custom":false,"dnssec_enabled":true,"disable_ipv6":false,"upstream_mode":"load_balance","blocked_response_ttl":10,"cache_size":4194304,"cache_ttl_min":0,"cache_ttl_max":0,"cache_enabled":true,"cache_optimistic":false,"resolve_clients":true,"use_private_ptr_resolvers":false,"local_ptr_upstreams":[],"blocking_ipv4":"","blocking_ipv6":"","protection_disabled_until":"2026-12-17T02:39:35.099338928Z","edns_cs_custom_ip":""},"access":{"allowed_clients":[],"disallowed_clients":[],"blocked_hosts":["version.bind","id.server","hostname.bind"]},"filtering":{"filters":[{"url":"https://adguardteam.github.io/HostlistsRegistry/assets/filter_1.txt","name":"AdGuard DNS filter","id":1,"rules_count":0,"enabled":true},{"url":"https://adguardteam.github.io/HostlistsRegistry/assets/filter_2.txt","name":"AdAway Default Blocklist","id":2,"rules_count":0,"enabled":false},{"url":"/opt/adguardhome/work/userfilters/local.txt","name":"Local list","last_updated":"2026-12-17T02:29:34Z","id":1797474574,"rules_count":1,"enabled":true}],"whitelist_filters":null,"user_rules":["||ads.example^","@@||ok.example^"],"interval":24,"enabled":true},"safebrowsing":{"enabled":false},"parental":{"enabled":false},"safesearch":{"enabled":false,"bing":true,"duckduckgo":true,"ecosia":true,"google":true,"pixabay":true,"yandex":true,"youtube":true},"blocked_services":{"schedule":{"time_zone":"UTC"},"ids":[]},"rewrites":[{"domain":"nas.lan","answer":"192.0.2.10","enabled":true}],"rewrite_settings":{"enabled":true},"clients":{"clients":[{"safe_search":{"enabled":false,"bing":false,"duckduckgo":false,"ecosia":false,"google":false,"pixabay":false,"yandex":false,"youtube":false},"blocked_services_schedule":{"time_zone":"UTC"},"name":"tv","blocked_services":null,"ids":["192.0.2.50"],"tags":["device_tv"],"upstreams":null,"filtering_enabled":false,"parental_enabled":false,"safebrowsing_enabled":false,"use_global_blocked_services":true,"use_global_settings":true,"ignore_querylog":false,"ignore_statistics":false,"upstreams_cache_size":0,"upstreams_cache_enabled":false}],"auto_clients":[{"whois_info":{},"ip":"172.31.94.1","name":"","source":"ARP"},{"whois_info":{},"ip":"127.0.0.1","name":"localhost","source":"etc/hosts"},{"whois_info":{},"ip":"::1","name":"localhost","source":"etc/hosts"},{"whois_info":{},"ip":"ff00::","name":"ip6-mcastprefix","source":"etc/hosts"},{"whois_info":{},"ip":"ff02::2","name":"ip6-allrouters","source":"etc/hosts"},{"whois_info":{},"ip":"172.31.94.2","name":"bf1e3787aaae","source":"etc/hosts"},{"whois_info":{},"ip":"172.31.94.150","name":"printer","source":"DHCP"},{"whois_info":{},"ip":"fe00::","name":"ip6-localnet","source":"etc/hosts"},{"whois_info":{},"ip":"ff02::1","name":"ip6-allnodes","source":"etc/hosts"}],"supported_tags":["device_audio","device_camera","device_gameconsole","device_laptop","device_nas","device_other","device_pc","device_phone","device_printer","device_securityalarm","device_tablet","device_tv","os_android","os_ios","os_linux","os_macos","os_other","os_windows","user_admin","user_child","user_regular"]},"querylog":{"ignored":[],"interval":7776000000,"enabled":true,"ignored_enabled":false,"anonymize_client_ip":false},"stats":{"ignored":[],"interval":86400000,"enabled":true,"ignored_enabled":false},"dhcp":{"interface_name":"eth0","v4":{"gateway_ip":"172.31.94.1","range_start":"172.31.94.100","range_end":"172.31.94.110","subnet_mask":"255.255.255.0","lease_duration":86400},"v6":{"range_start":"","lease_duration":0},"leases":[],"static_leases":[{"mac":"aa:bb:cc:00:00:01","ip":"172.31.94.150","hostname":"printer"}],"enabled":false}}')

API_V0_107_68 = json.loads('{"status":{"version":"v0.107.68","language":"","dns_addresses":["127.0.0.1","::1","172.31.94.2"],"dns_port":53,"http_port":3000,"protection_disabled_duration":598940,"protection_enabled":false,"dhcp_available":true,"running":true},"profile":{"name":"backuparr","language":"","theme":"auto"},"dns":{"upstream_dns":["https://dns10.quad9.net/dns-query"],"upstream_dns_file":"","bootstrap_dns":["9.9.9.10","149.112.112.10","2620:fe::10","2620:fe::fe:10"],"fallback_dns":[],"protection_enabled":false,"ratelimit":20,"ratelimit_subnet_len_ipv4":24,"ratelimit_subnet_len_ipv6":56,"upstream_timeout":10,"ratelimit_whitelist":[],"blocking_mode":"default","edns_cs_enabled":false,"edns_cs_use_custom":false,"dnssec_enabled":false,"disable_ipv6":false,"upstream_mode":"","blocked_response_ttl":10,"cache_size":4194304,"cache_ttl_min":0,"cache_ttl_max":0,"cache_enabled":true,"cache_optimistic":false,"resolve_clients":true,"use_private_ptr_resolvers":false,"local_ptr_upstreams":[],"blocking_ipv4":"","blocking_ipv6":"","protection_disabled_until":"2026-12-17T02:39:43.062481261Z","edns_cs_custom_ip":""},"access":{"allowed_clients":[],"disallowed_clients":[],"blocked_hosts":["version.bind","id.server","hostname.bind"]},"filtering":{"filters":[{"url":"https://adguardteam.github.io/HostlistsRegistry/assets/filter_1.txt","name":"AdGuard DNS filter","id":1,"rules_count":0,"enabled":true},{"url":"https://adguardteam.github.io/HostlistsRegistry/assets/filter_2.txt","name":"AdAway Default Blocklist","id":2,"rules_count":0,"enabled":false},{"url":"/opt/adguardhome/work/userfilters/local.txt","name":"Local list","last_updated":"2026-12-17T02:29:42Z","id":1797474582,"rules_count":1,"enabled":true}],"whitelist_filters":null,"user_rules":["||ads.example^","@@||ok.example^"],"interval":24,"enabled":true},"safebrowsing":{"enabled":false},"parental":{"enabled":false},"safesearch":{"enabled":false,"bing":true,"duckduckgo":true,"ecosia":true,"google":true,"pixabay":true,"yandex":true,"youtube":true},"blocked_services":{"schedule":{"time_zone":"UTC"},"ids":[]},"rewrites":[{"domain":"nas.lan","answer":"192.0.2.10","enabled":true}],"rewrite_settings":{"enabled":true},"clients":{"clients":[{"safe_search":{"enabled":false,"bing":false,"duckduckgo":false,"ecosia":false,"google":false,"pixabay":false,"yandex":false,"youtube":false},"blocked_services_schedule":{"time_zone":"UTC"},"name":"tv","blocked_services":null,"ids":["192.0.2.50"],"tags":["device_tv"],"upstreams":null,"filtering_enabled":false,"parental_enabled":false,"safebrowsing_enabled":false,"safesearch_enabled":false,"use_global_blocked_services":true,"use_global_settings":true,"ignore_querylog":false,"ignore_statistics":false,"upstreams_cache_size":0,"upstreams_cache_enabled":false}],"auto_clients":[{"whois_info":{},"ip":"172.31.94.1","name":"","source":"ARP"},{"whois_info":{},"ip":"127.0.0.1","name":"localhost","source":"etc/hosts"},{"whois_info":{},"ip":"fe00::","name":"ip6-localnet","source":"etc/hosts"},{"whois_info":{},"ip":"ff02::1","name":"ip6-allnodes","source":"etc/hosts"},{"whois_info":{},"ip":"172.31.94.150","name":"printer","source":"DHCP"},{"whois_info":{},"ip":"::1","name":"localhost","source":"etc/hosts"},{"whois_info":{},"ip":"ff00::","name":"ip6-mcastprefix","source":"etc/hosts"},{"whois_info":{},"ip":"ff02::2","name":"ip6-allrouters","source":"etc/hosts"},{"whois_info":{},"ip":"172.31.94.2","name":"401f4dc40721","source":"etc/hosts"}],"supported_tags":["device_audio","device_camera","device_gameconsole","device_laptop","device_nas","device_other","device_pc","device_phone","device_printer","device_securityalarm","device_tablet","device_tv","os_android","os_ios","os_linux","os_macos","os_other","os_windows","user_admin","user_child","user_regular"]},"querylog":{"ignored":[],"interval":7776000000,"enabled":true,"anonymize_client_ip":false},"stats":{"ignored":[],"interval":86400000,"enabled":true},"dhcp":{"interface_name":"eth0","v4":{"gateway_ip":"172.31.94.1","subnet_mask":"255.255.255.0","range_start":"172.31.94.100","range_end":"172.31.94.110","lease_duration":86400},"v6":{"range_start":"","lease_duration":0},"leases":[],"static_leases":[{"mac":"aa:bb:cc:00:00:01","ip":"172.31.94.150","hostname":"printer"}],"enabled":false}}')


def api_backup(path, version="v1.0.2", parts=None, **changes):
    """An API backup as Backuparr writes it, at path. parts: the API answers
    (v1.0.2's by default); changes replace or (None) remove a part."""
    data = {"backuparr": {"adguardhome_version": version, "method": "api", "made": "2026-12-16T03:00:00Z"},
            **json.loads(json.dumps(parts or API_V1_0_2))}
    for part, value in changes.items():
        if value is None:
            data.pop(part, None)
        else:
            data[part] = value
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return path


def folder_backup(path, version="v1.0.2", members=None, settings=SETTINGS_V1_0_2, querylog=False):
    """A folder backup as Backuparr writes it, at path. members: {name: bytes
    or text} added, or None to leave one of the usual ones out."""
    files = {
        "backuparr-adguardhome.json": json.dumps({"adguardhome_version": version, "method": "folders",
                                                  "querylog": querylog, "made": "2026-12-16T03:00:00Z"}),
        "AdGuardHome.yaml": settings,
        "data/leases.json": json.dumps({"version": 1, "leases": [
            {"expires": "", "ip": "172.31.94.150", "hostname": "printer", "mac": "aa:bb:cc:00:00:01", "static": True}]}),
        "data/filters/1797474574.txt": "! Title: Local list\n||local.test^\n",
        "userfilters/local.txt": "||local.test^\n",
    }
    for name, data in (members or {}).items():
        if data is None:
            files.pop(name, None)
        else:
            files[name] = data
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return path
