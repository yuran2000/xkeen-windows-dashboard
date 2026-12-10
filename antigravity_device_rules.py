"""Edit exact per-device Antigravity routes while retaining other template text."""
import ipaddress
import json
import re


TAG = "xkeen-antigravity-ipv6"
UNSPECIFIED = object()


def _address(rule, domains):
    source = rule.get("source", rule.get("sourceIP"))
    if not isinstance(source, list) or len(source) != 1 or not isinstance(source[0], str):
        return None
    try:
        network = ipaddress.IPv4Network(source[0])
    except ValueError:
        return None
    address = str(network.network_address)
    if network.prefixlen != 32:
        return None
    keys = {"type", "inboundTag", "network", "port", "domain", "outboundTag",
            "source" if "source" in rule else "sourceIP"}
    if "ruleTag" in rule:
        keys.add("ruleTag")
    if (set(rule) != keys or rule.get("type") != "field" or rule.get("network") != "tcp"
            or str(rule.get("port")) != "443" or not isinstance(rule.get("outboundTag"), str)
            or not rule["outboundTag"] or rule.get("ruleTag") not in (None, TAG, TAG + "-" + address)
            or not isinstance(rule.get("inboundTag"), list) or not isinstance(rule.get("domain"), list)
            or set(rule["inboundTag"]) != {"redirect", "tproxy"} or set(rule["domain"]) != set(domains)):
        return None
    return address


def device_rules(rules, domains):
    return [{"address": address, "exit": rule["outboundTag"]} for rule in rules
            if isinstance(rule, dict) and (address := _address(rule, domains))]


def _includes_port_443(ports):
    for item in str(ports).split(","):
        bounds = item.strip().split("-", 1)
        try:
            if int(bounds[0]) <= 443 <= int(bounds[-1]):
                return True
        except ValueError:
            return True  # Не доказано, что ограничение исключает порт 443.
    return False


def _domain_matches(pattern, hosts):
    kind, sep, value = pattern.partition(":")
    if not sep:
        return any(pattern.lower() in host for host in hosts)
    value = value.lower() if kind != "regexp" else value
    if kind == "full":
        return value in hosts
    if kind == "domain":
        return any(host == value or host.endswith("." + value) for host in hosts)
    if kind == "keyword":
        return any(value in host for host in hosts)
    if kind == "regexp":
        try:
            return any(re.search(value, host) for host in hosts)
        except re.error:
            raise ValueError("Шаблон содержит неверное регулярное выражение домена.") from None
    return False


def _overlaps(rule, address, domains):
    inbounds = rule.get("inboundTag")
    if inbounds and not {"redirect", "tproxy"}.intersection(inbounds):
        return False
    if rule.get("network") and "tcp" not in str(rule["network"]).replace(" ", "").split(","):
        return False
    if "port" in rule and not _includes_port_443(rule["port"]):
        return False
    hosts = [host.removeprefix("full:").lower() for host in domains]
    patterns = rule.get("domain", [])
    if patterns and not any(_domain_matches(pattern, hosts) for pattern in patterns):
        return False
    # Правила IP-адресов назначения и других прикладных протоколов решаются
    # по данным самого соединения. Здесь проверяются явные домены и правила устройств.
    if not patterns and ("ip" in rule or "protocol" in rule):
        return False
    sources = rule.get("source", rule.get("sourceIP", []))
    if not sources:
        return True
    for source in sources:
        try:
            if ipaddress.IPv4Address(address) in ipaddress.ip_network(source, strict=False):
                return True
        except ValueError:
            continue
    return False


def edit_rule(template, address, tag, hosts, slots, expected=UNSPECIFIED):
    try:
        address = str(ipaddress.IPv4Address(address))
    except (ValueError, TypeError):
        raise ValueError("Нужен IPv4 выбранного компьютера.") from None
    domains = ["full:" + host for host in hosts]
    # Mask template slots and whole-line comments without moving JSON offsets.
    lines = template.splitlines(keepends=True)
    masked = "".join(re.sub(r"[^\r\n]", " ", line) if line.strip() in slots
                     or line.lstrip().startswith("//") else line for line in lines)
    document = json.loads(masked)
    rules = document["routing"]["rules"]
    decoder = json.JSONDecoder()
    arrays = []
    for match in re.finditer(r'"rules"\s*:\s*(?=\[)', masked):
        value, end = decoder.raw_decode(masked, match.end())
        if value == rules:
            arrays.append((match.end(), end))
    if len(arrays) != 1:
        raise ValueError("Не удалось однозначно определить список правил.")
    start, end = arrays[0]
    cursor = start + 1
    target = None
    general_rules = []
    for index, rule in enumerate(rules):
        while masked[cursor].isspace() or masked[cursor] == ",":
            cursor += 1
        _, stop = decoder.raw_decode(masked, cursor)
        if _overlaps(rule, address, domains):
            if _address(rule, domains) == address:
                if target is not None:
                    raise ValueError("Для этого IPv4 найдено несколько одинаковых правил.")
                target = (index, cursor, stop)
            elif rule.get("source") or rule.get("sourceIP"):
                raise ValueError("Для этого IPv4 есть пересекающиеся правила. Изменения не применены.")
            else:
                general_rules.append(cursor)
        cursor = stop
    current = rules[target[0]]["outboundTag"] if target else ""
    if expected is not UNSPECIFIED and current != expected:
        raise ValueError("Правило изменилось. Требуется повторная проверка и выбор выхода.")
    anchors = list(re.finditer(r"(?m)^[ \t]*__AI_RULE_BLOCK__[ \t]*(?=\r?$)", template))
    anchor = anchors[0].start() if len(anchors) == 1 and start < anchors[0].start() < end else None
    position = min([pos for pos in (anchor, target[1] if target else None) if pos is not None], default=end)
    if tag and any(pos < position for pos in general_rules):
        raise ValueError("Перед назначением уже действует общее правило этих подключений. Проверьте порядок маршрутов.")
    move_before_ai = tag and target and anchor is not None and target[1] > anchor
    if (not tag and not target) or (tag == current and not move_before_ai):
        return template
    if move_before_ai:
        without = edit_rule(template, address, None, hosts, slots, current)
        return edit_rule(without, address, tag, hosts, slots, "")
    if tag:
        rule = {"type": "field", "ruleTag": TAG + "-" + address, "inboundTag": ["redirect", "tproxy"],
                "source": [address + "/32"], "network": "tcp", "port": "443",
                "domain": domains, "outboundTag": tag}
        encoded = json.dumps(rule, ensure_ascii=False)
    if target:
        index, left, right = target
        if tag:
            return template[:left] + encoded + template[right:]
        # Remove one separator. Preserve all surrounding comments and template slots.
        tail = re.match(r"\s*,", masked[right:end])
        if tail:
            comma = right + tail.end() - 1
            return template[:left] + template[right:comma] + template[comma+1:]
        comma = masked.rfind(",", start, left)
        if index and comma >= 0:
            return template[:comma] + template[comma+1:left] + template[right:]
        return template[:left] + template[right:]
    if anchor is None:
        raise ValueError("Шаблон XKeen не содержит однозначного места для правила AI.")
    eol = "\r\n" if "\r\n" in template else "\n"
    return template[:anchor] + "      " + encoded + "," + eol + template[anchor:]
