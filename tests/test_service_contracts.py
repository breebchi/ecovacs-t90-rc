"""Shared decoding rejects ambiguous or non-finite operations before any I/O."""
import unittest
from pydantic import TypeAdapter, ValidationError
from server.contracts import ActionRequest, TurnAction, RoomsAction, ServiceError

class ContractTests(unittest.TestCase):
    def request(self, operation, arguments):
        return dict(request_id='r1', expected_instance_id='i1', expected_connection_generation=1,
                    operation=operation, arguments=arguments)

    def test_discriminated_arguments(self):
        adapter = TypeAdapter(ActionRequest)
        result = adapter.validate_python(self.request('turn', {'direction': 'left', 'degrees': 40}))
        self.assertIsInstance(result, TurnAction)
        with self.assertRaises(ValidationError):
            adapter.validate_python(self.request('move', {'direction': 'left', 'degrees': 40}))

    def test_nonfinite_and_ranges(self):
        adapter = TypeAdapter(ActionRequest)
        for angle in [float('nan'), float('inf'), 0, -1, 361]:
            with self.subTest(angle=angle), self.assertRaises(ValidationError):
                adapter.validate_python(self.request('turn', {'direction': 'left', 'degrees': angle}))
        for pulses in [0, 11, True, 1.5]:
            with self.subTest(pulses=pulses), self.assertRaises(ValidationError):
                adapter.validate_python(self.request('move', {'direction': 'forward', 'pulses': pulses}))

    def test_room_ids_are_opaque_strings(self):
        adapter = TypeAdapter(ActionRequest)
        result = adapter.validate_python(self.request('clean_rooms', {'rooms': ['kitchen:a', '02']}))
        self.assertIsInstance(result, RoomsAction)
        self.assertEqual(result.arguments.rooms, ['kitchen:a', '02'])
        with self.assertRaises(ValidationError):
            adapter.validate_python(self.request('clean_rooms', {'rooms': [2]}))

    def test_import_boundary(self):
        from pathlib import Path
        for path in ['server/contracts.py', 'server/service.py']:
            text = Path(path).read_text()
            self.assertNotIn('from fastapi', text)
            self.assertNotIn('from mcp', text)

if __name__ == '__main__': unittest.main()
