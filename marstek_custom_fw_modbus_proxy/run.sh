#!/usr/bin/with-contenv bashio
# Derived from the run script of Akulatraxas/ha-modbusproxy (Apache License 2.0).

set +x

CONFIG_FILE=./modbus.config.yaml
CACHE_KEYS="unit_id fast low ultra write_hold stats_interval clock"

echo "Preparing to run modbus-proxy"

echo "devices:" > "${CONFIG_FILE}"

# option <key> <prefix> <default>: the per device value, else the global one.
option() {
    local value
    value=$(bashio::config "${2}${1}" "")
    if [ -z "${value}" ] || [ "${value}" = "null" ]; then
        value=$(bashio::config "${1}" "${3}")
    fi
    echo "${value}"
}

# add_device <host> <port> <listen port> <option prefix>
add_device() {
    local host=$1 port=$2 listen=$3 prefix=$4
    local timeout connection_time request_gap cache name key value

    timeout=$(option timeout "${prefix}" 10)
    connection_time=$(option connection_time "${prefix}" 0)
    request_gap=$(option request_gap "${prefix}" 0.08)
    cache=$(option cache "${prefix}" true)

    name=$(bashio::config "${prefix}name" "")
    if [ "${name}" = "null" ]; then
        name=""
    fi

    echo "Device: ${host}:${port} -> listening on 0:${listen} (timeout: ${timeout}s, connection_time: ${connection_time}s, request_gap: ${request_gap}s, cache: ${cache})"

    cat >> "${CONFIG_FILE}" <<EOF
  - modbus:
      url: ${host}:${port}
      timeout: ${timeout}
      connection_time: ${connection_time}
      request_gap: ${request_gap}
    listen:
      bind: 0:${listen}
EOF
    if [ -n "${name}" ]; then
        # Single quoted YAML: only the quote itself has to be doubled.
        printf "    name: '%s'\n" "$(printf '%s' "${name}" | sed "s/'/''/g")" >> "${CONFIG_FILE}"
    fi
    if [ "${cache}" = "true" ]; then
        printf '    cache:\n      enabled: true\n' >> "${CONFIG_FILE}"
        for key in ${CACHE_KEYS}; do
            value=$(option "${key}" "${prefix}" "")
            if [ -n "${value}" ] && [ "${value}" != "null" ]; then
                echo "      ${key}: ${value}" >> "${CONFIG_FILE}"
            fi
        done
    fi
}

# listen_port <index>: the entry's own listen port, empty when not set.
listen_port() {
    local value
    value=$(bashio::config "devices[${1}].listenport" "")
    if [ "${value}" != "null" ]; then
        echo "${value}"
    fi
}

if ! bashio::config.has_value 'devices'; then
    echo "No battery configured: add one under 'devices' on the configuration page."
    exit 1
fi

# Ports set by hand stay; the others get the next free one from 502 on.
taken=" "
for i in $(bashio::config 'devices|keys'); do
    taken="${taken}$(listen_port "${i}") "
done
next=502
enabled=0
for i in $(bashio::config 'devices|keys'); do
    listen=$(listen_port "${i}")
    if [ -z "${listen}" ]; then
        while [[ "${taken}" == *" ${next} "* ]]; do
            next=$((next + 1))
        done
        listen=${next}
        next=$((next + 1))
    fi
    # A disabled entry still takes its port, so that no other port moves.
    if [ "$(bashio::config "devices[${i}].status")" = "disabled" ]; then
        echo "Disabled: $(bashio::config "devices[${i}].upstreamhost") (port ${listen} stays unused)"
        continue
    fi
    enabled=$((enabled + 1))
    add_device \
        "$(bashio::config "devices[${i}].upstreamhost")" \
        "$(option upstreamport "devices[${i}]." 502)" \
        "${listen}" \
        "devices[${i}]."
done

if [ "${enabled}" -eq 0 ]; then
    echo "No battery is enabled: add or enable one under 'devices' on the configuration page."
    exit 1
fi

cat >> "${CONFIG_FILE}" <<EOF
logging:
  version: 1
  formatters:
    standard:
      format: "%(asctime)s %(levelname)8s %(name)s: %(message)s"
  handlers:
    console:
      class: logging.StreamHandler
      formatter: standard
  root:
    handlers: ['console']
    level: $(bashio::config 'loglevel' 'INFO')
EOF

echo "Generated Config"
cat "${CONFIG_FILE}"

exec /srv/venv/bin/modbus-proxy -c "${CONFIG_FILE}"
