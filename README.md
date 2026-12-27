# Mutant RTL

Find the bugs your Verilog testbench misses, and get the tests that catch them.

A testbench that prints "passed" may be checking almost nothing. That matters more now that AI tools write both the Verilog and its tests. In the public RTLLM benchmark, for example, the testbench for `fixed_point_adder` still says "Your Design Passed" when the adder is replaced by a multiplier.

Mutant RTL plants small, realistic bugs in your design, one at a time, and runs your testbench on each. For every bug that goes unnoticed it does one of two things:

- it proves, with Yosys, that the change makes no difference to the hardware, or
- it writes a short Verilog test that passes on your design and fails on the bug.

```console
$ mutant-rtl fifo.v --tb fifo_tb.v
34 bugs planted, 31 caught, 2 missed, 1 harmless (1 s)

MISSED 1  fifo.v:19  the number is one too high
    - assign empty = (count == 0);
    + assign empty = (count == 1);
    caught by mutant-rtl-out/missed_01.v

MISSED 2  fifo.v:28  the condition is always true
    - if (do_push) begin
    + if (1'b1) begin
    caught by mutant-rtl-out/missed_02.v

Score: 94% of the bugs that matter were caught.
With the 2 new tests in mutant-rtl-out: 100%.
```

This is the example in `examples/`. The testbench there pushes three words and pops them again, and never looks at `empty` while the FIFO is in reset.

## Install

You need Python 3.11 or newer, [Icarus Verilog](https://github.com/steveicarus/iverilog) and [Yosys](https://github.com/YosysHQ/yosys), on Linux. It is not tested on macOS.

```bash
sudo apt install iverilog yosys
git clone https://github.com/sheikhabdullah-dev/mutant-rtl
cd mutant-rtl
python3 -m venv .venv
.venv/bin/pip install .
cd examples
../.venv/bin/mutant-rtl fifo.v --tb fifo_tb.v
```

## Use

Run it in your project folder. Your files are never changed: every bug is planted in a temporary copy.

| Need | Option |
|---|---|
| Several design files | list them all; `--lib FILE` for files that should get no bugs |
| Another simulator, make or cocotb | `--run "make test"` instead of `--tb` |
| Your own words for success or failure | `--pass REGEX`, `--fail REGEX` |
| A quick look at a large design | `--max 50` |
| Only the list of missed bugs | `--no-tests` (Yosys is not needed) |
| A check in CI | `--min-score 90` exits with 1 below 90% |
| Include folders and macros | `-I DIR`, `-D NAME=VALUE` |

A run counts as failed when it exits with an error, hangs, or prints a word such as "error", "failed" or "mismatch". "0 errors" is understood as success.

With Verilator, keep the compiler's own messages out of the result:

```bash
mutant-rtl fifo.v --run "verilator --binary --timing -Wno-fatal --top-module fifo_tb fifo.v fifo_tb.v -o sim > /dev/null 2>&1 && obj_dir/sim"
```

Results go to `mutant-rtl-out/`: one `missed_NN.v` for each new test, and `report.json`. The exit code is 0, 1 for a score below `--min-score`, or 2 for an error.

The expected values in a new test are recorded from your design as it is now. They show what the testbench was not looking at. Whether the value itself is right is for you to check.

## What it found in a public benchmark

[RTLLM](https://github.com/hkust-zhiyao/RTLLM) is used to grade AI models that write Verilog. Each of its 50 designs comes with a testbench that decides whether the model's answer is correct. All of them were run through Mutant RTL on 27 December 2026 ([commit 51ed553](https://github.com/hkust-zhiyao/RTLLM/tree/51ed553d0ffd32797a1a0a13e051656bf302c81f), Icarus Verilog 12.0, Yosys 0.33). 44 could be measured. The other 6 did not compile in Icarus Verilog 12, failed on their own reference design, or had no place for a bug.

- 1,604 bugs planted: 996 caught, 98 proved harmless, 510 missed.
- 11 testbenches caught everything that matters. 32 scored below 95%, and 8 below 50%.
- 87 new tests catch 287 of the 510 missed bugs.

Four of the weakest:

| Testbench | Score | Why |
|---|---|---|
| `fixed_point_adder`, `fixed_point_substractor` | 0% | the inputs come from `$random % (1 << 32)`, which is always `x`, so every output matches |
| `edge_detect` | 3% | it reports an error only when both outputs are wrong; a module that always outputs 0 passes |
| `square_wave` | 8% | it only checks that the output is not high for too long; an output that is always 0 passes |
| `sub_64bit` | 13% | `A - B < 0` is never true for unsigned numbers, so the overflow output is hardly checked |

## How it works

1. **Plant.** [slang](https://github.com/MikePopoloski/slang) parses the design, so bugs go into real expressions and not into comments, sizes, parameters or test code. The bugs are the usual slips: a flipped comparison, and for or, plus for minus, a missing not, a number off by one, swapped choices, a condition that is stuck, a register update that is missing.
2. **Run.** Your testbench runs on each buggy copy, in parallel.
3. **Prove.** For a missed bug, Yosys compares the two designs register by register. If they are equal, the bug is harmless and does not count.
4. **Search.** If not, Yosys looks for the shortest input sequence from power-up that makes an output differ, up to 20 clock cycles. Where Yosys cannot follow the design, such as with two clocks or latches, or finds nothing in time, long random runs are tried instead.
5. **Confirm.** The sequence becomes a test, and it is kept only if Icarus Verilog shows that it passes on the design and fails on the bug.

## Limits

- Some missed bugs stay without an answer. They count as missed, so the score is never too high because of them.
- Yosys reads Verilog and part of SystemVerilog. For other designs the list of missed bugs still works, but there are no proofs or new tests.
- In the new tests, `inout` ports are left unconnected, and only bugs that reach an output are found.
- "Harmless" means the same hardware when both designs power up in the same state. Bugs in `initial` blocks are not planted.
- VHDL is not supported.

## Related tools

- [MCY](https://github.com/YosysHQ/mcy) by YosysHQ changes the synthesized netlist and filters with formal checks that you script yourself. It has a graphical view and suits large, configured flows.
- [tb-mutation-kit](https://github.com/CoffeeBeforeArch7/tb-mutation-kit) plants bugs in the source and lists the missed ones, with a skill for AI assistants.
- [GateTruth](https://github.com/meetbhadra701-cloud/GateTruth) is a study that audits RTL benchmarks, RTLLM included, with the same idea.

Mutant RTL adds the step after the list: a proof that a missed bug is harmless, or a test that catches it.

## Tests

```bash
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest
```

One of the tests takes every bug that was proved harmless in a small design and compares it with the original in 400 random cycles.

## License

MIT
