from nexhdl import *



# Define a 2D coordinate structure
class Coord[W: int](Struct):
    x: Logic[W]
    y: Logic[W]
    
    def __add__(self, other):
        return Coord[W](x=self.x + other.x, y=self.y + other.y)

# Define sprite state with position and velocity
class SpriteState[W: int](Struct):
    pos: Coord[W]      # Current position
    vel: Coord[W]      # Velocity (can be negative)
    color: Logic[3]    # RGB color (1 bit per channel)


class BouncingSprite[WIDTH: int, SCREEN_W: int, SCREEN_H: int](Module):
    """
    A hardware sprite that bounces around the screen!
    Updates position every clock cycle and reverses direction at boundaries.
    """
    clk:      INPUT[Clock]
    rst:      INPUT[Reset]
    enable:   INPUT[Logic[1]]
    init_vel: INPUT[Coord[WIDTH]]   # Initial velocity
    pos:      OUTPUT[Coord[WIDTH]]  # Current position
    color:    OUTPUT[Logic[3]]      # Current color
    bounce:   OUTPUT[Logic[1]]      # Pulses high when sprite bounces
    
    def build(self, io):
        # State registers
        sprite = Reg[SpriteState[WIDTH]](init=SpriteState[WIDTH](
            pos=Coord[WIDTH](x=SCREEN_W // 2, y=SCREEN_H // 2),
            vel=Coord[WIDTH](x=0, y=0),
            color=0b101  # Magenta
        ))
        started = Reg[Logic[1]](init=0)

        # init_vel is picked up on the first enabled cycle
        vel = Mux[Coord[WIDTH]](started, sprite.vel, io.init_vel)

        def move(pos, v, size):
            """Advance one axis, stopping at the wall and reversing on contact."""
            # Two extra bits so positions past either wall are still representable
            target = pos.zext(WIDTH + 2) + v.sext(WIDTH + 2)
            low  = target.si < 0
            high = target.si > (size - 1)
            new_pos = Mux[Logic[WIDTH]](low, Logic[WIDTH](0),
                      Mux[Logic[WIDTH]](high, Logic[WIDTH](size - 1), target[0:WIDTH]))
            hit = low | high
            new_v = Mux[Logic[WIDTH]](hit, ~v + 1, v)   # two's complement negation
            return new_pos, new_v, hit

        x, vx, hit_x = move(sprite.pos.x, vel.x, SCREEN_W)
        y, vy, hit_y = move(sprite.pos.y, vel.y, SCREEN_H)
        any_bounce = hit_x | hit_y

        # Cycle colors on bounce (for fun visual effect!)
        new_color = Mux[Logic[3]](any_bounce, sprite.color + 1, sprite.color)

        # Update state on clock edge
        with io.clk.posedge, io.rst.negedge:
            started.next = started | io.enable
            sprite.next = Mux[SpriteState[WIDTH]](
                io.enable,
                SpriteState[WIDTH](
                    pos=Coord[WIDTH](x=x, y=y),
                    vel=Coord[WIDTH](x=vx, y=vy),
                    color=new_color
                ),
                sprite  # Hold current state if disabled
            )

        # Output current state
        io.pos = sprite.pos
        io.color = sprite.color
        io.bounce = any_bounce & io.enable


# Bonus: Multi-sprite system!
class SpriteField[N_SPRITES: int, WIDTH: int, SCREEN_W: int, SCREEN_H: int](Module):
    """Multiple sprites bouncing around - spatial generation in action!"""
    clk:       INPUT[Clock]
    rst:       INPUT[Reset]
    enable:    INPUT[Logic[1]]
    positions: OUTPUT[Array[N_SPRITES, Coord[WIDTH]]]
    colors:    OUTPUT[Array[N_SPRITES, Logic[3]]]
    
    def build(self, io):
        # Spatially generate N_SPRITES instances in parallel!
        sprites = [
            BouncingSprite[WIDTH, SCREEN_W, SCREEN_H](
                clk=io.clk,
                rst=io.rst,
                enable=io.enable,
                init_vel=Coord[WIDTH](x=i+1, y=(N_SPRITES-i))  # Different velocities
            )
            for i in range(N_SPRITES)
        ]
        
        # Collect outputs into arrays (spatial aggregation)
        io.positions = Array[N_SPRITES, Coord[WIDTH]]([s.pos for s in sprites])
        io.colors = Array[N_SPRITES, Logic[3]]([s.color for s in sprites])


# Simulation: Watch the sprite bounce!
if __name__ == "__main__":
    print("🎮 Retro Sprite Engine Simulation 🎮\n")
    
    # Create a single sprite on a 64x48 screen
    dut = BouncingSprite[8, 64, 48]()
    
    with dut.simulate() as sim:
        # Reset
        sim.io.rst = 0
        sim.io.enable = 1
        sim.io.init_vel = {"x": 2, "y": 3}
        sim.tick()
        sim.io.rst = 1
        
        # Run for 100 cycles and track the bouncing
        print("Cycle | X  | Y  | Color | Bounce")
        print("------|----|----|-------|-------")
        
        for cycle in range(50):
            sim.tick()
            pos = sim.io.pos
            assert pos['x'] < 64 and pos['y'] < 48
            color = sim.io.color
            bounce = "💥" if sim.io.bounce else "  "
            # Print every cycle
            print(f"{cycle:5} | {pos['x']:2} | {pos['y']:2} | {color:3b}   | {bounce}")
            
        
        print("\n✨ Sprite bounced around the screen!")
        print(f"Final position: ({sim.io.pos['x']}, {sim.io.pos['y']})")
    

    # Now simulate a field of 4 sprites!
    print("\n" + "="*50)
    print("🌟 Multi-Sprite Field (4 sprites) 🌟\n")
    # N_SPRITES, WIDTH, SCREEN_W, SCREEN_H
    field = SpriteField[4, 8, 64, 48]()
    
    with field.simulate() as sim:
        sim.io.rst = 0
        sim.io.enable = 1
        sim.tick()
        sim.io.rst = 1
        
        # Run for 30 cycles
        print("Cycle | Sprite Positions (x,y)")
        print("------|" + "-"*40)
        
        for cycle in range(30):
            sim.tick()
            positions = sim.io.positions
            assert all(p['x'] < 64 and p['y'] < 48 for p in positions)
            
            if cycle % 5 == 0:
                pos_str = " | ".join([f"({pos['x']:2},{pos['y']:2})" for pos in positions])
                print(f"{cycle:5} | {pos_str}")
        
        assert len({(p["x"], p["y"]) for p in sim.io.positions}) == 4
        print("\n🎨 All sprites are bouncing independently!")

