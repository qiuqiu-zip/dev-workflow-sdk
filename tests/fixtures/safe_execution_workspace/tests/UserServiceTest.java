public class UserServiceTest {
    public boolean greetReturnsName() {
        return "Ada".equals(new UserService().greet("Ada"));
    }
}
