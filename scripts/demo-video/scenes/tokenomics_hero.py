"""An explanatory walkthrough: what the tool answers, in the order you ask it.

Not a tour of the navigation, and not a zoom onto a big number for its own
sake. Each shot is one question a buyer actually has, and the push-in is what
points at the answer:

  1. What is this costing us?          -- the spend tile, and the seat saving
  2. What is it being spent on?        -- cost over time, stacked by model
  3. Where is it going?                -- per repository, and who is on each
  4. What did one repository cost?     -- billed against seat-covered
  5. Did it reach a pull request?      -- the attribution the product rests on

Every number comes from `make demo`, so the shots reproduce and the totals
still add up if a viewer freeze-frames one.
"""

EMAIL = "owner@acme.dev"
PASSWORD = "tokenomics-demo"  # noqa: S105 -- the seeded demo password, printed by `make demo`


def sign_in(rec, base_url: str) -> None:
    """Runs before the first frame, so none of it is recorded.

    Login is identifier-first: the address decides the realm, then the password
    form appears. Recording it would spend four seconds on a form every viewer
    has already seen a thousand times.
    """
    page = rec.page
    page.goto(f"{base_url}/login", wait_until="networkidle")
    page.fill("input[type=email]", EMAIL)
    page.keyboard.press("Enter")
    page.wait_for_timeout(800)
    page.fill("input[type=password]", PASSWORD)
    page.keyboard.press("Enter")
    page.wait_for_url("**/overview**", timeout=15000)
    page.wait_for_timeout(1200)


def scene(rec, base_url: str) -> None:
    sign_in(rec, base_url)

    # 1. What is this costing us, and what did the seats absorb.
    rec.goto(f"{base_url}/overview?org=demo", settle=1.4)
    rec.set_safe_area("main")
    rec.hold(1.1)
    rec.zoom_to_fit(".tile", pad=95, seconds=1.0)
    rec.hold(2.0)

    # 2. What it went on. Held at full width rather than pushed into: the
    #    chart's point is the whole stack -- Claude, the in-house Bedrock
    #    agents, Mistral, whatever else a team reached for -- and cropping into
    #    a few bars shows less of it than simply letting it sit on screen.
    rec.zoom_to(1.0, seconds=0.8)
    rec.hold(2.4)

    # 3. Where it is going, and who is on each repository.
    #    Held at full width like the chart: the answer is the whole table --
    #    four repositories, who is on each, and what each one cost -- and a
    #    crop into one row shows less of that than the table already does.
    rec.click_on("nav a[href^='/repositories']", move=0.32)
    rec.set_safe_area("main")
    rec.hold(3.4)

    # 4. One repository: what it billed, and what the seats already covered.
    rec.move_to("tbody tr:first-child a", seconds=0.22)
    rec.click()
    rec.zoom_to(1.0, seconds=0.7)
    rec.set_safe_area("main")
    rec.hold(1.5)
    rec.zoom_to_fit(".tile", pad=95, seconds=0.9)
    rec.hold(2.2)
    rec.zoom_to(1.0, seconds=0.8)
    rec.hold(0.3)

    # 5. The claim the whole product rests on: cost landing on a pull request.
    rec.click_on("nav a[href^='/pull-requests']", move=0.32)
    rec.set_safe_area("main")
    rec.hold(1.4)
    _, pr_y = rec.point_of("tbody tr")
    rec.zoom_to(1.45, (0, pr_y + 40), seconds=0.9, align="left")
    rec.hold(2.4)
    rec.zoom_to(1.0, seconds=0.8)
    rec.hold(0.6)

    rec.loop_back(0.7)
