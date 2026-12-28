import struct
import unittest

from src.mqtt_reader import (
    _extract_response,
    make_read_request,
    modbus_crc,
)


class TestMqttModbusFrames(unittest.TestCase):
    def test_request_contains_expected_address_count_and_crc(self):
        request = make_read_request(1, 1000, 84)

        self.assertEqual(request.hex(), "010303e80054c445")
        self.assertEqual(modbus_crc(request[:-2]), request[-2:])

    def test_response_parser_handles_chunks_and_discards_request_echo(self):
        data = struct.pack(">84H", *([0] * 84))
        frame = bytes((1, 3, 168)) + data
        response = frame + modbus_crc(frame)
        buffer = bytearray(make_read_request(1, 1000, 84))

        self.assertIsNone(_extract_response(buffer, 1, 84))
        buffer.extend(response[:40])
        self.assertIsNone(_extract_response(buffer, 1, 84))
        buffer.extend(response[40:])

        self.assertEqual(_extract_response(buffer, 1, 84), [0] * 84)

    def test_response_parser_rejects_invalid_crc(self):
        data = struct.pack(">2H", 0x4366, 0)
        frame = bytes((1, 3, 4)) + data
        response = frame + modbus_crc(frame)
        buffer = bytearray(response[:-1] + bytes((response[-1] ^ 0xFF,)))

        self.assertIsNone(_extract_response(buffer, 1, 2))


if __name__ == "__main__":
    unittest.main()
