`timescale 1ns / 1ps
// The kind of testbench that gets written quickly: push three words, pop them, compare.
module fifo_tb;
    reg clk = 0, rst_n = 0, push = 0, pop = 0;
    reg [7:0] din = 0;
    wire [7:0] dout;
    wire full, empty;
    wire [2:0] count;
    integer i, errors = 0;

    fifo dut (.clk(clk), .rst_n(rst_n), .push(push), .pop(pop), .din(din),
              .dout(dout), .full(full), .empty(empty), .count(count));

    always #5 clk = ~clk;

    initial begin
        repeat (2) @(negedge clk);
        rst_n = 1;
        for (i = 1; i <= 3; i = i + 1) begin
            push = 1; din = i * 17;
            @(negedge clk);
        end
        push = 0;
        for (i = 1; i <= 3; i = i + 1) begin
            if (dout !== i * 17) errors = errors + 1;
            pop = 1;
            @(negedge clk);
        end
        pop = 0;
        if (!empty) errors = errors + 1;
        if (errors == 0) $display("All tests passed");
        else $display("%0d tests failed", errors);
        $finish;
    end
endmodule
