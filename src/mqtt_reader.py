import csv
import math
import os
import queue
import struct
import threading
import time

import paho.mqtt.client as mqtt

from .config import (
    MEASUREMENTS,
    MEASUREMENTS_MAIN,
    MEASUREMENTS_THD_I,
    MEASUREMENTS_THD_U,
)


READ_BLOCKS = (
    (1000, 84, MEASUREMENTS_MAIN),
    (4000, 6, MEASUREMENTS_THD_I),
    (5000, 6, MEASUREMENTS_THD_U),
)


def modbus_crc(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return bytes((crc & 0xFF, crc >> 8))


def make_read_request(slave_id, address, count):
    frame = bytes(
        (
            slave_id,
            0x03,
            address >> 8,
            address & 0xFF,
            count >> 8,
            count & 0xFF,
        )
    )
    return frame + modbus_crc(frame)


def _extract_response(buffer, slave_id, count):
    response_header = bytes((slave_id, 0x03, count * 2))
    exception_header = bytes((slave_id, 0x83))
    response_length = 5 + count * 2

    while True:
        response_index = buffer.find(response_header)
        exception_index = buffer.find(exception_header)
        candidates = [
            index
            for index in (response_index, exception_index)
            if index >= 0
        ]
        if not candidates:
            del buffer[:-2]
            return None

        index = min(candidates)
        is_exception = index == exception_index
        frame_length = 5 if is_exception else response_length
        if len(buffer) < index + frame_length:
            if index:
                del buffer[:index]
            return None

        frame = bytes(buffer[index : index + frame_length])
        if modbus_crc(frame[:-2]) != frame[-2:]:
            del buffer[: index + 1]
            continue

        del buffer[: index + frame_length]
        if is_exception:
            raise RuntimeError(f"ME231 returned Modbus exception {frame[2]}")
        return list(struct.unpack(f">{count}H", frame[3:-2]))


def _read_block(client, responses, response_buffer, cfg, stop_event, address, count):
    request = make_read_request(cfg["slave_id"], address, count)
    info = client.publish(cfg["mqtt_down_topic"], request, qos=0)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        raise ConnectionError(f"Publikacja MQTT nie powiodła się (kod {info.rc}).")

    deadline = time.monotonic() + cfg["response_timeout"]
    while not stop_event.is_set():
        registers = _extract_response(response_buffer, cfg["slave_id"], count)
        if registers is not None:
            return registers

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Brak poprawnej odpowiedzi Modbus dla rejestrów "
                f"{address}-{address + count - 1} na temacie "
                f"{cfg['mqtt_up_topic']}."
            )
        try:
            response_buffer.extend(responses.get(timeout=min(0.2, remaining)))
        except queue.Empty:
            pass
    return None


def read_all_via_mqtt(client, responses, response_buffer, cfg, stop_event):
    values = {}
    for address, count, measurement_map in READ_BLOCKS:
        registers = _read_block(
            client,
            responses,
            response_buffer,
            cfg,
            stop_event,
            address,
            count,
        )
        if registers is None:
            return None
        for name, register_address in measurement_map.items():
            offset = register_address - address
            raw = struct.pack(">HH", registers[offset], registers[offset + 1])
            value = struct.unpack(">f", raw)[0]
            if not math.isfinite(value):
                raise ValueError(f"Niepoprawna wartość rejestru dla {name}.")
            values[name] = round(value, 3)
    return values


def mqtt_worker(cfg, stop_event, buffer_lock, live_buffer, status_queue=None):
    """Odpytuje ME231 przez MQTT i zapisuje pomiary do CSV."""
    csv_file = cfg["csv_file"]
    file_exists = os.path.isfile(csv_file)
    csv_headers = ["Czas"] + list(MEASUREMENTS.keys())
    responses = queue.Queue()
    connected = threading.Event()
    subscribed = threading.Event()
    connection_errors = queue.Queue()

    def report(kind, message):
        if status_queue is not None:
            status_queue.put((kind, message))

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            connection_errors.put(f"Broker odrzucił połączenie: {reason_code}")
            connected.set()
            return
        connected.set()
        result, _ = client.subscribe(cfg["mqtt_up_topic"], qos=0)
        if result != mqtt.MQTT_ERR_SUCCESS:
            connection_errors.put(
                f"Nie udało się zasubskrybować {cfg['mqtt_up_topic']} "
                f"(kod {result})."
            )
            subscribed.set()

    def on_subscribe(client, userdata, mid, reason_code_list, properties):
        if any(reason.is_failure for reason in reason_code_list):
            connection_errors.put(
                f"Broker odrzucił subskrypcję {cfg['mqtt_up_topic']}: "
                f"{reason_code_list}"
            )
        subscribed.set()

    def on_message(client, userdata, message):
        if message.topic == cfg["mqtt_up_topic"] and not message.retain:
            responses.put(message.payload)

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=cfg["mqtt_client_id"],
    )
    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message

    try:
        report(
            "status",
            f"Łączenie z brokerem MQTT {cfg['mqtt_host']}:{cfg['mqtt_port']}...",
        )
        client.connect(cfg["mqtt_host"], cfg["mqtt_port"], keepalive=60)
        client.loop_start()

        if not connected.wait(timeout=10):
            raise TimeoutError("Przekroczono czas łączenia z brokerem MQTT.")
        if not connection_errors.empty():
            raise ConnectionError(connection_errors.get())
        if not subscribed.wait(timeout=10):
            raise TimeoutError(
                f"Przekroczono czas subskrypcji {cfg['mqtt_up_topic']}."
            )
        if not connection_errors.empty():
            raise ConnectionError(connection_errors.get())

        report("status", f"Połączono MQTT. Zapis do {csv_file}")
        response_buffer = bytearray()
        with open(csv_file, mode="a", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=csv_headers, delimiter=";")
            if not file_exists:
                writer.writeheader()

            while not stop_event.is_set():
                started = time.monotonic()
                timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
                values = read_all_via_mqtt(
                    client, responses, response_buffer, cfg, stop_event
                )
                if values is None:
                    break

                writer.writerow({"Czas": timestamp, **values})
                file.flush()
                with buffer_lock:
                    live_buffer.append(
                        {"t": time.strftime("%H:%M:%S"), **values}
                    )

                sleep_time = max(0.0, cfg["poll_interval"] - (time.monotonic() - started))
                if stop_event.wait(sleep_time):
                    break
    except FileNotFoundError:
        report("error", f"Nie znaleziono katalogu dla pliku: {csv_file}")
        stop_event.set()
    except PermissionError:
        report("error", f"Brak uprawnień do zapisu pliku: {csv_file}")
        stop_event.set()
    except (OSError, ValueError, ConnectionError, TimeoutError, RuntimeError) as exc:
        report("error", f"Błąd odczytu MQTT: {exc}")
        stop_event.set()
    except Exception as exc:
        report("error", f"Nieoczekiwany błąd zbierania danych MQTT: {exc}")
        stop_event.set()
    finally:
        if client.is_connected():
            client.disconnect()
        client.loop_stop()
