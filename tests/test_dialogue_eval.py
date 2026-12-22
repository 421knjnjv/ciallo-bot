"""Keep the V6 offline scenarios in the ordinary host regression suite."""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]

class EvaluationTests(unittest.TestCase):
    def test_scenarios(self):
        for name in ('dialogue_cases.example.json','boundary_cases.example.json'):
            with self.subTest(name=name):
                result=subprocess.run([sys.executable,str(ROOT/'tools/evaluate_dialogue.py'),
                                       '--cases',str(ROOT/'examples'/name)],capture_output=True,text=True,timeout=60)
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)

if __name__=='__main__':unittest.main()
