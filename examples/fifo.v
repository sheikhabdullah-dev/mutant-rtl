module fifo #(parameter WIDTH = 8, DEPTH = 4) (
    input  wire             clk,
    input  wire             rst_n,
    input  wire             push,
    input  wire             pop,
    input  wire [WIDTH-1:0] din,
    output wire [WIDTH-1:0] dout,
    output wire             full,
    output wire             empty,
    output reg  [2:0]       count
);
    reg [WIDTH-1:0] mem [0:DEPTH-1];
    reg [1:0] wptr, rptr;

    wire do_push = push && !full;
    wire do_pop  = pop && !empty;

    assign full  = (count == DEPTH);
    assign empty = (count == 0);
    assign dout  = mem[rptr];

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            wptr  <= 0;
            rptr  <= 0;
            count <= 0;
        end else begin
            if (do_push) begin
                mem[wptr] <= din;
                wptr <= wptr + 1;
            end
            if (do_pop)
                rptr <= rptr + 1;
            case ({do_push, do_pop})
                2'b10:   count <= count + 1;
                2'b01:   count <= count - 1;
                default: count <= count;
            endcase
        end
    end
endmodule
